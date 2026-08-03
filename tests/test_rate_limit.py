from app.broker.rate_limit import MIN_CALL_SPACING_SECONDS, RATE_LIMIT_BACKOFF_SECONDS, paced_call


def _clock(start=0.0):
    state = {"now": start}

    def monotonic_fn():
        return state["now"]

    def sleep_fn(seconds):
        state["now"] += seconds

    return monotonic_fn, sleep_fn, state


def test_first_call_never_sleeps():
    monotonic_fn, sleep_fn, state = _clock()
    sleeps = []
    result = paced_call(
        lambda: "ok",
        sleep_fn=lambda s: (sleeps.append(s), sleep_fn(s)),
        monotonic_fn=monotonic_fn,
    )
    assert result == "ok"
    assert sleeps == []


def test_second_call_too_soon_waits_out_the_remaining_spacing():
    monotonic_fn, sleep_fn, state = _clock()
    sleeps = []

    def recording_sleep(seconds):
        sleeps.append(seconds)
        sleep_fn(seconds)

    paced_call(lambda: "first", sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)
    state["now"] += 0.1  # only 0.1s elapsed — less than MIN_CALL_SPACING_SECONDS
    paced_call(lambda: "second", sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)

    assert len(sleeps) == 1
    assert sleeps[0] == MIN_CALL_SPACING_SECONDS - 0.1


def test_call_spaced_far_enough_apart_does_not_wait():
    monotonic_fn, sleep_fn, state = _clock()
    sleeps = []

    def recording_sleep(seconds):
        sleeps.append(seconds)
        sleep_fn(seconds)

    paced_call(lambda: "first", sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)
    state["now"] += MIN_CALL_SPACING_SECONDS + 1  # plenty of time has passed
    paced_call(lambda: "second", sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)

    assert sleeps == []


def test_rate_limit_error_triggers_backoff_then_reraises():
    monotonic_fn, sleep_fn, state = _clock()
    sleeps = []

    def recording_sleep(seconds):
        sleeps.append(seconds)
        sleep_fn(seconds)

    def raises_rate_limit():
        raise Exception("Too many requests")

    try:
        paced_call(raises_rate_limit, sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)
        assert False, "expected the exception to propagate"
    except Exception as exc:
        assert "Too many requests" in str(exc)

    assert RATE_LIMIT_BACKOFF_SECONDS in sleeps


def test_non_rate_limit_error_does_not_trigger_backoff():
    monotonic_fn, sleep_fn, state = _clock()
    sleeps = []

    def recording_sleep(seconds):
        sleeps.append(seconds)
        sleep_fn(seconds)

    def raises_other():
        raise ValueError("some unrelated bug")

    try:
        paced_call(raises_other, sleep_fn=recording_sleep, monotonic_fn=monotonic_fn)
        assert False, "expected the exception to propagate"
    except ValueError:
        pass

    assert sleeps == []


def test_paced_call_passes_through_args_and_kwargs():
    captured = {}

    def fn(a, b, keyword=None):
        captured["args"] = (a, b)
        captured["keyword"] = keyword
        return a + b

    monotonic_fn, sleep_fn, _ = _clock()
    result = paced_call(fn, 1, 2, keyword="x", sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)
    assert result == 3
    assert captured == {"args": (1, 2), "keyword": "x"}
