"""
Tests for --align (pyly/align.py, run_lyrics.run_align) and the Whisper
limits --limit-cpu / --limit-gpu.

Whisper never runs: whisper_words is patched with made-up word timings.
Files are written only in temporary folders.
"""
from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pyly import whisper_offline
from pyly.align import LrcLine, align_lrc, format_lrc, parse_lrc
from pyly.options import RunOptions

SONG = [
   (10000, "Is this the real life?"),
   (14000, "Is this just fantasy?"),
   (18000, "Caught in a landslide"),
   (22000, "No escape from reality"),
   (26000, "Open your eyes"),
   (30000, "Look up to the skies and see"),
]


def _lines(song=SONG):
   return [LrcLine(ms, text) for ms, text in song]


def _sung(song=SONG, shift_ms=0, word_ms=400):
   """Whisper-style words for the song, each line sung shift_ms later than the .lrc says."""
   words = []
   for ms, text in song:
      for k, w in enumerate(text.split()):
         words.append((w, (ms + shift_ms + k * word_ms) / 1000))
   return words


class TestParse(unittest.TestCase):
   def test_headers_lines_and_repeated_stamps(self):
      headers, lines = parse_lrc("[ar:Queen]\n[PyLy:https://lrclib.net/x]\n"
                                 "[00:20.50][01:10.00] Mama\n[00:10.00] Is this the real life?\n")
      self.assertEqual(headers, ["[ar:Queen]", "[PyLy:https://lrclib.net/x]"])
      self.assertEqual([(l.ms, l.text) for l in lines],
                       [(10000, "Is this the real life?"), (20500, "Mama"), (70000, "Mama")])

   def test_round_trip_keeps_text(self):
      headers, lines = parse_lrc(format_lrc(["[ar:Queen]"], _lines()))
      self.assertEqual([l.text for l in lines], [t for _, t in SONG])


class TestAlign(unittest.TestCase):
   def test_steady_offset_is_corrected(self):
      result = align_lrc(_lines(), _sung(shift_ms=3000))
      self.assertTrue(result.matches_song and result.changed)
      self.assertEqual([l.ms for l in result.lines], [ms + 3000 for ms, _ in SONG])
      self.assertAlmostEqual(result.moved_median_ms, 3000, delta=10)

   def test_in_time_lyrics_stay(self):
      result = align_lrc(_lines(), _sung())
      self.assertFalse(result.changed)

   def test_misheard_first_word_still_anchors_the_line(self):
      words = _sung(shift_ms=2000)
      words[0] = ("Iz", words[0][1])   # "Is" misheard
      self.assertEqual(align_lrc(_lines(), words).lines[0].ms, 12000)

   def test_other_song_is_not_moved(self):
      words = [("we", 1.0), ("will", 1.4), ("rock", 1.8), ("you", 2.2)] * 10
      result = align_lrc(_lines(), words)
      self.assertFalse(result.matches_song)

   def test_repeat_later_in_song_does_not_steal_a_line(self):
      song = SONG + [(40000, "Is this the real life?"), (44000, "Is this just fantasy?")]
      # The .lrc's first two lines are sung on time; the same words come back at 40 s.
      result = align_lrc(_lines(song), _sung(song))
      self.assertEqual(result.lines[0].ms, 10000)
      self.assertFalse(result.changed)

   def test_unmatched_lines_follow_their_neighbours(self):
      words = [w for w in _sung(shift_ms=1500) if w[0] not in ("Caught", "in", "a", "landslide")]
      result = align_lrc(_lines(), words)
      self.assertEqual(result.lines[2].ms, 19500)

   def test_unheard_outro_keeps_its_times(self):
      # Whisper misses the last two (quiet) lines; they must not pile up on
      # the last word it did hear.
      words = [w for w in _sung(shift_ms=1000) if w[1] < 26]
      result = align_lrc(_lines(), words)
      self.assertEqual([l.ms for l in result.lines[-2:]], [27000, 31000])

   def test_nothing_starts_after_the_song_ends(self):
      result = align_lrc(_lines(), _sung(shift_ms=3000), end_ms=30000)
      self.assertEqual(result.lines[-1].ms, 30000)

   def test_some_untimed_lines_do_not_break_it(self):
      lines = _lines()[:3] + [LrcLine(None, "No escape from reality")] + _lines()[4:]
      result = align_lrc(lines, _sung(shift_ms=2000))
      self.assertEqual(result.lines[0].ms, 12000)


class TestRunAlign(unittest.TestCase):
   def setUp(self):
      self.tmp = tempfile.TemporaryDirectory()
      self.album = Path(self.tmp.name) / "Queen" / "A Night at the Opera"
      self.album.mkdir(parents=True)
      self.song = self.album / "11 Bohemian Rhapsody.mp3"
      self.song.write_bytes(b"")
      self.lrc = self.song.with_suffix(".lrc")
      self.lrc.write_text("[ar:Queen]\n[PyLy:https://lrclib.net/api/get/1]\n" +
                          "".join(f"[00:{ms // 1000:02d}.00] {t}\n" for ms, t in SONG), encoding="utf-8")
      self.addCleanup(self.tmp.cleanup)

   def run_align(self, **kw):
      from pyly.run_lyrics import run_align
      out = io.StringIO()
      with patch("pyly.whisper_offline.whisper_words", return_value=_sung(shift_ms=2500)), \
           patch("pyly.lyrics_fetch.get_audio_duration_s", return_value=None), \
           redirect_stdout(out):
         code = run_align(RunOptions(paths=[self.album], align=True, **kw))
      return code, out.getvalue()

   def test_aligns_and_keeps_backup(self):
      code, out = self.run_align()
      self.assertEqual(code, 0)
      self.assertIn("1 - ALIGNED", out)
      headers, lines = parse_lrc(self.lrc.read_text(encoding="utf-8"))
      self.assertEqual(lines[0].ms, 12500)
      self.assertIn("[PyLy:https://lrclib.net/api/get/1]", headers)
      self.assertTrue(any(h.startswith("[pyly_aligned:") for h in headers))
      self.assertIn("[00:10.00]", self.lrc.with_name(self.lrc.name + ".bak").read_text(encoding="utf-8"))

   def test_second_run_keeps_the_original_backup(self):
      self.run_align()
      text = self.lrc.read_text(encoding="utf-8")
      self.lrc.write_text(text.replace("[00:12.50]", "[00:13.50]"), encoding="utf-8")
      self.run_align()
      self.assertIn("[00:10.00]", self.lrc.with_name(self.lrc.name + ".bak").read_text(encoding="utf-8"))

   def test_preview_writes_nothing(self):
      before = self.lrc.read_text(encoding="utf-8")
      _, out = self.run_align(preview=True)
      self.assertIn("WOULD ALIGN", out)
      self.assertEqual(self.lrc.read_text(encoding="utf-8"), before)
      self.assertFalse(self.lrc.with_name(self.lrc.name + ".bak").exists())

   def test_whisper_made_lrc_is_skipped(self):
      self.lrc.write_text("[ar:Queen]\n[00:10.00] Is this the real life?\n", encoding="utf-8")
      _, out = self.run_align()
      self.assertIn("1 Whisper-made", out)
      self.assertIn("0 - ALIGNED", out)


class TestLimits(unittest.TestCase):
   def tearDown(self):
      whisper_offline.set_whisper_limits(None, None)

   def test_no_limits_is_plain_whisper(self):
      cmd = whisper_offline._whisper_command(["song.mp3"], "cuda")
      self.assertEqual(cmd[1:4], ["-m", "whisper", "song.mp3"])
      self.assertEqual(whisper_offline._priority_flags(), 0)

   def test_gpu_zero_means_cpu_only(self):
      whisper_offline.set_whisper_limits(None, 0)
      cmd = whisper_offline._whisper_command(["song.mp3"], "cuda")
      self.assertEqual(cmd[-2:], ["--device", "cpu"])

   def test_gpu_share_caps_memory_inside_whisper(self):
      whisper_offline.set_whisper_limits(None, 40)
      cmd = whisper_offline._whisper_command(["song.mp3"], "cuda")
      self.assertEqual(cmd[1], "-c")
      self.assertIn("set_per_process_memory_fraction(0.4)", cmd[2])

   def test_cpu_share_sets_threads(self):
      whisper_offline.set_whisper_limits(50, None)
      with patch("os.cpu_count", return_value=16):
         cmd = whisper_offline._whisper_command(["song.mp3"], None)
         env = whisper_offline._limited_env({})
      self.assertEqual(cmd[-2:], ["--threads", "8"])
      self.assertEqual(env["OMP_NUM_THREADS"], "8")

   def test_cli_rejects_bad_percentage(self):
      from pyly.cli import main
      with tempfile.TemporaryDirectory() as home, \
           patch("pathlib.Path.home", return_value=Path(home)), \
           patch.dict("os.environ", {"PYLY_CONFIG": str(Path(home) / "none.ini")}):
         err = io.StringIO()
         with patch("sys.stderr", err):
            self.assertEqual(main([home, "--align", "--limit-cpu", "0"]), 2)
         self.assertIn("--limit-cpu", err.getvalue())


if __name__ == "__main__":
   unittest.main()
