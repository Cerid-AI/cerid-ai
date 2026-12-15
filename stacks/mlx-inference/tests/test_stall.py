# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The GPU thread's stall reading and the watcher's log rule. No MLX: the
engine is built without its threads and given the queues the loop keeps."""

from __future__ import annotations

import queue

import serve


def engine(beat: float, waiting: int = 0) -> serve.Engine:
    e = object.__new__(serve.Engine)
    e._beat = beat
    e._doing = "generating on default-g"
    e._inbox = queue.Queue()
    for _ in range(waiting):
        e._inbox.put(object())
    e._active, e._pending_heavy, e._embeds, e._embeds_waiting = [], [], [], []
    e._waiting = {"small": [], "default": []}
    return e


def test_a_thread_past_the_limit_with_work_waiting_is_stalled():
    reading = engine(beat=1000.0, waiting=2).gpu_loop(now=1000.0 + serve.STALL_S)
    assert reading == {"stalled_s": serve.STALL_S, "since_pass_s": serve.STALL_S, "waiting": 2, "doing": "generating on default-g"}


def test_an_idle_thread_is_never_stalled_and_a_busy_one_only_past_the_limit():
    assert engine(beat=0.0).gpu_loop(now=10_000.0)["stalled_s"] is None
    assert engine(beat=1000.0, waiting=1).gpu_loop(now=1000.0 + serve.STALL_S - 1)["stalled_s"] is None


def test_work_in_any_queue_counts_as_waiting():
    e = engine(beat=0.0)
    e._waiting["default"].append(object())
    e._embeds_waiting.append(object())
    assert e.gpu_loop(now=serve.STALL_S)["waiting"] == 2


def test_a_stall_is_logged_once_after_two_reads_and_once_when_it_clears():
    seen = reported = False
    lines = []
    for stalled_s in [None, 130.0, 135.0, 140.0, None, None]:
        line, seen, reported = serve.stall_transition(stalled_s, seen, reported)
        lines.append(line)
    assert lines == [None, None, "stalled", None, "resumed", None]


def test_one_read_over_the_limit_is_not_a_stall():
    line, seen, reported = serve.stall_transition(130.0, False, False)
    assert (line, reported) == (None, False)
    assert serve.stall_transition(None, seen, reported) == (None, False, False)
