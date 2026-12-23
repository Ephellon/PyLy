from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _project_root_dir() -> Path:
   # repo layout →
   # PyLy/
   #   ff/
   #   pyly/
   return Path(__file__).resolve().parents[1]


def _bundled_ff_dir() -> Path:
   return _project_root_dir() / "ff"


def _find_system_ffmpeg() -> str | None:
   return shutil.which("ffmpeg")


def _env_with_bundled_ffmpeg(base_env: dict[str, str] | None = None) -> tuple[dict[str, str], str]:
   """
   Prefer system ffmpeg on PATH. If not found, prepend ./ff to PATH.
   Returns: (env, ffmpeg_source_string)
   """
   env = dict(base_env) if base_env else dict(os.environ)

   sys_ff = _find_system_ffmpeg()
   if sys_ff:
      return env, "system PATH"

   ff_dir = _bundled_ff_dir()
   ff_exe = ff_dir / "ffmpeg.exe"

   if ff_exe.exists():
      # Prepend bundled folder for the Whisper subprocess only.
      old = env.get("PATH", "")
      env["PATH"] = str(ff_dir) + (os.pathsep + old if old else "")
      return env, f"bundled ({ff_exe})"

   return env, "missing"


def _log_append(log_path: Path | None, msg: str) -> None:
   if not log_path:
      return
   try:
      with open(log_path, "a", encoding="utf-8", newline="\n") as f:
         f.write(msg.rstrip("\n") + "\n")
   except Exception:
      pass


def _is_progress_spam(line: str) -> bool:
   """
   Whisper uses tqdm (and other tools) that emit carriage-return progress updates.
   We keep logs clean by discarding lines that look like progress bars.
   """
   if not line:
      return True

   # If it's a carriage-return style update, it's almost always a progress bar.
   if "\r" in line:
      return True

   s = line.strip()
   if not s:
      return True

   # Typical tqdm patterns: " 12%|###...| 123/999 [..]"
   if "|" in s and "%" in s:
      return True

   # Another common: "0/19961 [00:00<?, ?frames/s]"
   if "[" in s and "]" in s and "/" in s and ("it/s" in s or "frames/s" in s):
      return True

   return False


# Interpreter that runs `-m whisper`. PyLy itself needs only the stdlib, so it
# often runs under a Python that lacks Whisper/torch; point this at one that
# has them. Order: set_whisper_python() (--whisper-python), then
# $PYLY_WHISPER_PYTHON, then the Python running PyLy.
_WHISPER_PYTHON_ENV = "PYLY_WHISPER_PYTHON"
_whisper_python_override: str | None = None
_whisper_checked: dict[str, str | None] = {}   # interpreter -> error (None = ok)


def set_whisper_python(path: str | None) -> None:
   global _whisper_python_override
   _whisper_python_override = path or None


def _whisper_python() -> str:
   return _whisper_python_override or os.environ.get(_WHISPER_PYTHON_ENV) or sys.executable


# --limit-cpu / --limit-gpu: percentages, None = no limit.
_limit_cpu: int | None = None
_limit_gpu: int | None = None

# Started with `python -c` instead of `python -m whisper` when GPU memory is
# capped: the cap must be set inside the Whisper process before it loads the model.
_GPU_CAP_LAUNCHER = (
   "import sys, torch\n"
   "if torch.cuda.is_available():\n"
   "   torch.cuda.set_per_process_memory_fraction({fraction})\n"
   "from whisper.transcribe import cli\n"
   "sys.argv = ['whisper'] + sys.argv[1:]\n"
   "cli()\n"
)
# Windows priority class for a capped run, so other programs win the CPU.
_BELOW_NORMAL_PRIORITY = 0x00004000


def set_whisper_limits(cpu_percent: int | None, gpu_percent: int | None) -> None:
   """Remember --limit-cpu / --limit-gpu for every Whisper run that follows."""
   global _limit_cpu, _limit_gpu
   _limit_cpu, _limit_gpu = cpu_percent, gpu_percent


def _whisper_command(args: list[str], device: str | None) -> list[str]:
   """
   The full Whisper command line for these arguments, with the limits applied:
   a CPU thread count, CPU-only when the GPU share is 0, and a GPU memory cap.
   """
   python = _whisper_python()
   if _limit_gpu is not None and 0 < _limit_gpu < 100:
      cmd = [python, "-c", _GPU_CAP_LAUNCHER.format(fraction=_limit_gpu / 100)]
   else:
      cmd = [python, "-m", "whisper"]
   cmd += args
   if _limit_gpu == 0:
      device = "cpu"
   if device:
      cmd += ["--device", str(device)]
   if _limit_cpu is not None:
      cmd += ["--threads", str(_cpu_threads(_limit_cpu))]
   return cmd


def _cpu_threads(percent: int) -> int:
   """How many CPU threads a percentage of this computer's cores is (at least 1)."""
   return max(1, round((os.cpu_count() or 1) * percent / 100))


def _limited_env(env: dict[str, str]) -> dict[str, str]:
   """Cap the math libraries' thread pools too; Whisper's --threads only covers torch."""
   if _limit_cpu is not None:
      env = dict(env)
      threads = str(_cpu_threads(_limit_cpu))
      for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS"):
         env[name] = threads
   return env


def _priority_flags() -> int:
   """Run Whisper below normal priority on Windows whenever a limit is set."""
   limited = _limit_cpu is not None or _limit_gpu is not None
   return _BELOW_NORMAL_PRIORITY if (limited and os.name == "nt") else 0


def _check_whisper_importable(python: str) -> None:
   """
   Fail fast, once per run, when the interpreter can't import whisper —
   rather than letting every file spend seconds on a doomed subprocess.
   """
   if python not in _whisper_checked:
      try:
         proc = subprocess.run([python, "-c", "import whisper"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=120)
         err = None if proc.returncode == 0 else (proc.stderr.strip().splitlines() or ["import failed"])[-1]
      except (OSError, subprocess.TimeoutExpired) as exc:
         err = str(exc)
      _whisper_checked[python] = err
   err = _whisper_checked[python]
   if err:
      raise RuntimeError(
         f"Whisper is not usable with {python} ({err}). Install openai-whisper there, or point "
         f"--whisper-python / {_WHISPER_PYTHON_ENV} at a Python that has it."
      )


def whisper_to_srt(
   audio_path: Path,
   output_dir: Path,
   model: str = "small",
   language: str | None = None,
   device: str | None = None,
   log_path: Path | None = None,
) -> Path:
   """
   Runs offline Whisper via: python -m whisper <audio> ... -> writes <stem>.srt in output_dir
   Returns the expected .srt path.
   """

   audio_path = Path(audio_path)
   output_dir = Path(output_dir)

   if not audio_path.exists():
      raise FileNotFoundError(str(audio_path))

   _check_whisper_importable(_whisper_python())

   output_dir.mkdir(parents=True, exist_ok=True)

   out_srt = output_dir / (audio_path.stem + ".srt")

   args: list[str] = [
      str(audio_path),
      "--task", "transcribe",
      "--model", str(model),
      "--output_format", "srt",
      "--output_dir", str(output_dir),
      "--verbose", "False",
   ]

   if language:
      args += ["--language", str(language)]

   cmd = _whisper_command(args, device)
   env, ffmpeg_src = _env_with_bundled_ffmpeg()
   env = _limited_env(env)

   _log_append(log_path, "CMD: " + " ".join(cmd))
   _log_append(log_path, "FFMPEG: " + ffmpeg_src)

   if ffmpeg_src == "missing":
      raise RuntimeError("ffmpeg not found on PATH and bundled ./ff/ffmpeg.exe not found.")

   # Reduce progress spam in logs:
   # - TQDM_DISABLE sometimes works depending on upstream usage
   # - Still filter any progress-like lines as a failsafe
   env = dict(env)
   env.setdefault("TQDM_DISABLE", "1")

   # Run whisper with output captured so tqdm/progress doesn't reach the console.
   proc = subprocess.Popen(
      cmd,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      encoding="utf-8",
      errors="replace",
      env=env,
      cwd=str(output_dir),
      creationflags=_priority_flags(),
   )

   stdout_text, stderr_text = proc.communicate()
   rc = proc.returncode

   if log_path:
      if stderr_text and stderr_text.strip():
         _log_append(log_path, "WHISPER_STDERR:")
         for ln in stderr_text.splitlines():
            if not _is_progress_spam(ln):
               _log_append(log_path, ln)

      if stdout_text and stdout_text.strip():
         _log_append(log_path, "WHISPER_STDOUT:")
         for ln in stdout_text.splitlines():
            if not _is_progress_spam(ln):
               _log_append(log_path, ln)

   if rc != 0:
      raise RuntimeError(f"Whisper exited with code {rc} (see log: {log_path})")

   if not out_srt.exists():
      # Whisper sometimes changes output naming in odd edge cases; be explicit.
      raise RuntimeError(f"Whisper completed but expected SRT not found: {out_srt}")

   return out_srt


def whisper_words(
   audio_path: Path,
   model: str = "small",
   language: str | None = None,
   device: str | None = None,
   log_path: Path | None = None,
) -> list[tuple[str, float]]:
   """
   Run Whisper with word timestamps and return [(word, start seconds), ...]
   in song order. Used by --align. Whisper's JSON goes to a temporary folder,
   so nothing is left next to the song.
   """
   import json
   import tempfile

   audio_path = Path(audio_path)
   if not audio_path.exists():
      raise FileNotFoundError(str(audio_path))
   _check_whisper_importable(_whisper_python())

   with tempfile.TemporaryDirectory(prefix="pyly-align-") as tmp:
      out_dir = Path(tmp)
      args: list[str] = [
         str(audio_path),
         "--task", "transcribe",
         "--model", str(model),
         "--output_format", "json",
         "--word_timestamps", "True",
         "--output_dir", str(out_dir),
         "--verbose", "False",
      ]
      if language:
         args += ["--language", str(language)]
      cmd = _whisper_command(args, device)

      env, ffmpeg_src = _env_with_bundled_ffmpeg()
      if ffmpeg_src == "missing":
         raise RuntimeError("ffmpeg not found on PATH and bundled ./ff/ffmpeg.exe not found.")
      env = _limited_env(env)
      env.setdefault("TQDM_DISABLE", "1")
      _log_append(log_path, "CMD: " + " ".join(cmd))

      proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env, cwd=str(out_dir),
                            creationflags=_priority_flags())
      if proc.returncode != 0:
         tail = [ln for ln in (proc.stderr or "").splitlines() if not _is_progress_spam(ln)][-3:]
         raise RuntimeError(f"Whisper exited with code {proc.returncode}: {' | '.join(tail)}")

      out_json = out_dir / (audio_path.stem + ".json")
      if not out_json.exists():
         raise RuntimeError(f"Whisper completed but expected JSON not found: {out_json.name}")
      data = json.loads(out_json.read_text(encoding="utf-8"))

   words: list[tuple[str, float]] = []
   for seg in data.get("segments") or []:
      for w in seg.get("words") or []:
         text = str(w.get("word", "")).strip()
         if text and w.get("start") is not None:
            words.append((text, float(w["start"])))
   return words


def transcribe_to_srt(
   audio_path: Path,
   output_dir: Path,
   model: str = "small",
   language: str | None = None,
   device: str | None = None,
   log_path: Path | None = None,
) -> Path:
   """
   Wrapper used by pipeline.py. Kept for historical naming consistency.
   """
   return whisper_to_srt(
      audio_path=audio_path,
      output_dir=output_dir,
      model=model,
      language=language,
      device=device,
      log_path=log_path,
   )
