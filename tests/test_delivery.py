import datetime
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402


class FakeClient:
    """Mimics the parts of the SignalWire client we use.

    `outcomes` maps a phone number to the list of final statuses its successive
    send attempts will report, e.g. [("failed", 20001), ("delivered", None)].
    A status of "raise" makes the create() call itself throw.
    """

    def __init__(self, outcomes):
        self.outcomes = {k: list(v) for k, v in outcomes.items()}
        self.sent = []  # (to, sid)
        self.store = {}
        self.messages = self

    def create(self, from_, to, body):
        status, code = self.outcomes[to].pop(0)
        if status == "raise":
            raise RuntimeError("API down")
        sid = f"SM{len(self.sent)}"
        self.sent.append((to, sid))
        self.store[sid] = SimpleNamespace(status=status, error_code=code, error_message="x")
        return SimpleNamespace(sid=sid)

    def __call__(self, sid):
        return SimpleNamespace(fetch=lambda: self.store[sid])

    def attempts_to(self, to):
        return sum(1 for t, _ in self.sent if t == to)


def run(outcomes):
    client = FakeClient(outcomes)
    outgoing = [(to, "hi") for to in outcomes]
    results = main.deliver_with_retries(client, outgoing, sleep=lambda _: None)
    return client, None, results


def test_delivered_first_try_is_not_resent():
    client, _, results = run({"+16135550001": [("delivered", None)]})
    assert client.attempts_to("+16135550001") == 1
    assert results[0]["status"] == "delivered"
    assert results[0]["gave_up"] is False


def test_unknown_error_is_retried_until_delivered():
    client, _, results = run({"+16135550001": [("failed", 20001), ("delivered", None)]})
    assert client.attempts_to("+16135550001") == 2
    assert results[0]["status"] == "delivered"


def test_gives_up_after_max_attempts():
    client, _, results = run({"+16135550001": [("undelivered", 30003)] * 5})
    assert client.attempts_to("+16135550001") == main.MAX_SEND_ATTEMPTS
    assert results[0]["gave_up"] is True
    assert results[0]["error_code"] == "30003"


def test_permanent_error_is_not_retried():
    client, _, results = run({"+16135550001": [("failed", 30006)]})
    assert client.attempts_to("+16135550001") == 1
    assert results[0]["gave_up"] is True


def test_send_exception_is_retried():
    client, _, results = run({"+16135550001": [("raise", None), ("delivered", None)]})
    assert client.attempts_to("+16135550001") == 1  # the raising call never produced a SID
    assert results[0]["attempts"] == 2
    assert results[0]["status"] == "delivered"


def test_stuck_in_sent_is_left_pending_not_resent():
    client, _, results = run({"+16135550001": [("sent", None)]})
    assert client.attempts_to("+16135550001") == 1
    assert results[0]["status"] == "sent"
    assert results[0]["gave_up"] is False


def test_results_mask_phone_numbers():
    _, _, results = run({"+16135550001": [("delivered", None)]})
    assert results[0]["to"] == "***0001"


def test_time_range_uses_real_eastern_offset():
    # Winter (EST, -05:00) and summer (EDT, -04:00)
    start, end = main.get_tomorrow_time_range(datetime.date(2026, 12, 2))
    assert start == "2026-12-02T06:00:00-05:00"
    assert end.startswith("2026-12-02T23:59:59") and end.endswith("-05:00")
    start, _ = main.get_tomorrow_time_range(datetime.date(2026, 7, 2))
    assert start == "2026-07-02T06:00:00-04:00"
