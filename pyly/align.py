"""
Re-time an existing .lrc file to the song, using Whisper's word timings.

Downloaded synced lyrics are often timed for a different edition of the song
(a radio edit, a longer intro, a clean version), so every line shows up a few
seconds early or late. --align keeps the .lrc's own lines and words, listens
to the song with Whisper (word timestamps on), lines the two word lists up,
and moves each line to the moment its first words are actually sung.

When Whisper hears too few of the .lrc's words, the lyrics are probably for
another song (or another version) and the file is left alone and reported.

Steps for one file:
1. parse_lrc: split the .lrc into header tags and timed lines.
2. match_words: line up the .lrc words with Whisper's words (a weighted
   longest-common-subsequence, so order is kept and misheard words are skipped).
3. retime: each line with enough matched words gets an anchor time; anchors
   that jump out of order are dropped; lines without an anchor are placed
   between their neighbours using their old spacing.
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from .timecode import format_lrc_timestamp

# [mm:ss.xx] or [mm:ss.xxx] or [mm:ss]; a line may carry several stamps.
_STAMP_RX = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_TAG_RX = re.compile(r"^\[[A-Za-z_][\w\- ]*:.*\]$")

# Below this share of .lrc words heard, the lyrics are treated as not this song.
MIN_HEARD = 0.30
# Lines that move less than this are "already in time".
STILL_MS = 400
# A line needs this share of its words matched to anchor it.
LINE_ANCHOR = 0.34
# Roughly how long one sung word takes, to step back from the first matched
# word to the line's start when the line's first words were misheard.
WORD_MS = 280
# Second pass: a word may only match heard words this close to its expected time.
BAND_MS = 20000
# An anchor whose shift differs from its neighbours' by more than this is dropped.
STEADY_MS = 2500
# How many anchors on each side make up "its neighbours".
STEADY_SPAN = 3


@dataclass
class LrcLine:
   """One lyric line: its start time in ms (None = untimed) and its text."""
   ms: int | None
   text: str


@dataclass
class AlignResult:
   """What align_lrc found for one file."""
   lines: list[LrcLine]      # the re-timed lines (same text, same order)
   heard: float              # share of .lrc words Whisper also heard (0-1)
   anchored: int             # lines placed from their own words
   moved_median_ms: int      # typical shift, signed (+ = later)
   moved_max_ms: int         # biggest shift, absolute

   @property
   def matches_song(self) -> bool:
      return self.heard >= MIN_HEARD

   @property
   def changed(self) -> bool:
      return self.moved_max_ms >= STILL_MS


# ---------------------------------------------------------------------------
# .lrc reading and writing
# ---------------------------------------------------------------------------

def _stamp_ms(minutes: str, rest: str) -> int:
   rest = rest.replace(":", ".")
   if "." in rest:
      sec, frac = rest.split(".", 1)
      frac_ms = int((frac + "00")[:3])
   else:
      sec, frac_ms = rest, 0
   return (int(minutes) * 60 + int(sec)) * 1000 + frac_ms


def parse_lrc(text: str) -> tuple[list[str], list[LrcLine]]:
   """
   Split .lrc text into header tags ([ar:...], [PyLy:...], ...) and lyric lines.
   A line with several stamps ("[00:12.00][01:30.00] chorus") becomes one line
   per stamp, in time order, which is how players show it anyway.
   """
   headers: list[str] = []
   lines: list[LrcLine] = []
   for raw in text.splitlines():
      s = raw.strip()
      if not s:
         continue
      stamps = list(_STAMP_RX.finditer(s))
      if stamps and stamps[0].start() == 0:
         end = 0
         times = []
         for m in stamps:
            if m.start() != end:
               break
            times.append(_stamp_ms(m.group(1), m.group(2)))
            end = m.end()
         words = s[end:].strip()
         lines.extend(LrcLine(t, words) for t in times)
      elif _TAG_RX.match(s):
         headers.append(s)
      else:
         lines.append(LrcLine(None, s))
   if all(l.ms is not None for l in lines):
      lines.sort(key=lambda l: l.ms)
   return headers, lines


def format_lrc(headers: list[str], lines: list[LrcLine]) -> str:
   """Join header tags and timed lines back into .lrc text."""
   out = list(headers)
   for line in lines:
      stamp = f"[{format_lrc_timestamp(line.ms or 0)}]"
      out.append(f"{stamp} {line.text}".rstrip())
   return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Word matching
# ---------------------------------------------------------------------------

def tokens(text: str) -> list[str]:
   """Plain lowercase words: accents, apostrophes and punctuation removed."""
   text = unicodedata.normalize("NFKD", text.lower())
   text = "".join(c for c in text if not unicodedata.combining(c))
   text = text.replace("'", "").replace("’", "")
   return re.findall(r"[^\W_]+", text)


def _word_score(a: str, b: str) -> float:
   """1 for the same word, 0.8 for a near miss ("gonna"/"gon"), else 0."""
   if a == b:
      return 1.0
   if len(a) < 3 or len(b) < 3 or a[0] != b[0]:
      return 0.0
   return 0.8 if SequenceMatcher(None, a, b).ratio() >= 0.75 else 0.0


def match_words(ref: list[str], heard: list[str],
                window: list[tuple[int, int]] | None = None) -> list[int | None]:
   """
   For each reference word, the index of the heard word it lines up with (or
   None). A weighted longest common subsequence: order is kept, extra or
   misheard words on either side are skipped for free. `window`, when given,
   limits reference word i to heard words window[i][0] <= j < window[i][1],
   so a repeated chorus can't match a repeat a minute away.
   """
   n, m = len(ref), len(heard)
   if not n or not m:
      return [None] * n
   prev = [0.0] * (m + 1)
   # move[i][j]: 0 = took diagonal match, 1 = skipped ref word, 2 = skipped heard word
   move: list[bytearray] = [bytearray(m + 1)]
   for i in range(1, n + 1):
      cur = [0.0] * (m + 1)
      row = bytearray(m + 1)
      row[0] = 1
      a = ref[i - 1]
      lo, hi = window[i - 1] if window else (0, m)
      for j in range(1, m + 1):
         best, how = prev[j], 1
         if cur[j - 1] > best:
            best, how = cur[j - 1], 2
         s = _word_score(a, heard[j - 1]) if lo <= j - 1 < hi else 0.0
         if s and prev[j - 1] + s > best:
            best, how = prev[j - 1] + s, 0
         cur[j] = best
         row[j] = how
      move.append(row)
      prev = cur
   out: list[int | None] = [None] * n
   i, j = n, m
   while i > 0 and j > 0:
      how = move[i][j]
      if how == 0:
         out[i - 1] = j - 1
         i, j = i - 1, j - 1
      elif how == 1:
         i -= 1
      else:
         j -= 1
   return out


# ---------------------------------------------------------------------------
# Re-timing
# ---------------------------------------------------------------------------

def align_lrc(lines: list[LrcLine], words: list[tuple[str, float]],
              end_ms: int | None = None) -> AlignResult:
   """
   Re-time lines to Whisper's words [(word, start seconds), ...]. Text and
   line order never change; only the times do. end_ms is the song's length:
   no line may start after it (None = no limit).
   """
   ref: list[str] = []
   ref_line: list[int] = []
   ref_pos: list[int] = []
   for li, line in enumerate(lines):
      for k, tok in enumerate(tokens(line.text)):
         ref.append(tok)
         ref_line.append(li)
         ref_pos.append(k)
   heard: list[str] = []
   heard_ms: list[int] = []
   for word, start in words:
      for tok in tokens(word):
         heard.append(tok)
         heard_ms.append(int(round(start * 1000)))

   pairs = match_words(ref, heard)
   # Second pass: keep each word near where the .lrc puts it, after the
   # overall shift the first pass found. Repeated lines then match their own
   # repeat instead of a later one.
   ref_old = [lines[li].ms for li in ref_line]
   offsets = sorted(heard_ms[h] - ref_old[r] for r, h in enumerate(pairs)
                    if h is not None and ref_old[r] is not None)
   # Only when every line has a time: an untimed line has no expected spot.
   if offsets and all(t is not None for t in ref_old):
      shift = offsets[len(offsets) // 2]
      window = [(bisect.bisect_left(heard_ms, t + shift - BAND_MS),
                 bisect.bisect_right(heard_ms, t + shift + BAND_MS)) for t in ref_old]
      pairs = match_words(ref, heard, window)
   matched = sum(p is not None for p in pairs)
   heard_share = matched / len(ref) if ref else 0.0

   # Anchor: the first matched word of a line, stepped back by the words before
   # it at the line's own pace (from its first two matched words), else WORD_MS.
   counts = [0] * len(lines)
   found: list[list[tuple[int, int]]] = [[] for _ in lines]
   for r, h in enumerate(pairs):
      counts[ref_line[r]] += 1
      if h is not None:
         found[ref_line[r]].append((ref_pos[r], heard_ms[h]))
   anchors = {}
   for li, hits in enumerate(found):
      if not hits or len(hits) / counts[li] < LINE_ANCHOR:
         continue
      (pos, ms) = hits[0]
      step = WORD_MS
      if len(hits) > 1 and hits[1][0] > pos:
         step = min(600, max(150, (hits[1][1] - ms) // (hits[1][0] - pos)))
      anchors[li] = max(0, ms - pos * step)
   anchors = _keep_steady(_keep_in_order(anchors), lines)

   new_ms = _fill(lines, anchors)
   # Nothing may start after the song ends. (Not the last word Whisper
   # heard: it often misses a quiet or chanted outro that is still sung.)
   if end_ms is not None:
      new_ms = [min(t, end_ms) for t in new_ms]
   shifts = [new - (line.ms if line.ms is not None else new) for line, new in zip(lines, new_ms)]
   ordered = sorted(shifts)
   median = ordered[len(ordered) // 2] if ordered else 0
   retimed = [LrcLine(ms, line.text) for line, ms in zip(lines, new_ms)]
   return AlignResult(retimed, heard_share, len(anchors), median,
                      max((abs(s) for s in shifts), default=0))


def _keep_steady(anchors: dict[int, int], lines: list[LrcLine]) -> dict[int, int]:
   """
   Drop anchors whose shift (new time minus old) is far from the shift of the
   anchors around them. A downloaded .lrc is off by a steady amount, or one
   that changes at an edit; a single line jumping 20 s is a mismatch.
   """
   if any(line.ms is None for line in lines) or len(anchors) < 3:
      return anchors
   keys = sorted(anchors)
   shifts = [anchors[k] - lines[k].ms for k in keys]
   keep = {}
   for i, k in enumerate(keys):
      near = sorted(shifts[max(0, i - STEADY_SPAN):i + STEADY_SPAN + 1])
      if abs(shifts[i] - near[len(near) // 2]) <= STEADY_MS:
         keep[k] = anchors[k]
   return keep


def _keep_in_order(anchors: dict[int, int]) -> dict[int, int]:
   """
   Drop anchors that would put a line before an earlier one: keep the longest
   run of anchors whose times rise with the line order.
   """
   items = sorted(anchors.items())
   if not items:
      return {}
   # Longest non-decreasing subsequence by time (patience sorting).
   tails: list[int] = []
   tail_idx: list[int] = []
   parent = [-1] * len(items)
   for k, (_, t) in enumerate(items):
      pos = bisect.bisect_right(tails, t)
      if pos == len(tails):
         tails.append(t)
         tail_idx.append(k)
      else:
         tails[pos] = t
         tail_idx[pos] = k
      parent[k] = tail_idx[pos - 1] if pos else -1
   keep = []
   k = tail_idx[-1]
   while k != -1:
      keep.append(items[k])
      k = parent[k]
   return dict(reversed(keep))


def _fill(lines: list[LrcLine], anchors: dict[int, int]) -> list[int]:
   """
   Times for every line: anchors as found; lines between two anchors spread
   by their old spacing; lines before the first / after the last anchor
   shifted by that anchor's move. No anchors at all: old times unchanged.
   """
   old = [line.ms for line in lines]
   # Untimed lines get evenly spaced stand-in times so spacing still works.
   if any(t is None for t in old):
      old = [i * 3000 for i in range(len(lines))]
   if not anchors:
      return list(old)
   keys = sorted(anchors)
   out = list(old)
   for li in range(len(lines)):
      if li in anchors:
         out[li] = anchors[li]
         continue
      before = max((k for k in keys if k < li), default=None)
      after = min((k for k in keys if k > li), default=None)
      if before is not None and after is not None and old[after] != old[before]:
         frac = (old[li] - old[before]) / (old[after] - old[before])
         out[li] = int(anchors[before] + frac * (anchors[after] - anchors[before]))
      elif before is not None:
         out[li] = old[li] + anchors[before] - old[before]
      else:
         out[li] = old[li] + anchors[after] - old[after]
   # Never let a line start before the one above it.
   for li in range(1, len(out)):
      out[li] = max(out[li], out[li - 1])
   return [max(0, t) for t in out]
