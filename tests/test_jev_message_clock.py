from datetime import UTC, datetime
import json

import pytest

from app.core.db import Base, make_session_factory
from app.schemas.message import InboundMessage
from app.services.routing import RoutingService
from test_jev_answer_engine import engine as make_engine


@pytest.mark.parametrize(
    ("received_at", "expected_date", "expected_weekday"),
    [
        (datetime(2026, 12, 26, 6, 10, tzinfo=UTC), "2026-12-26", "суббота"),
        (datetime(2026, 12, 25, 20, 30, tzinfo=UTC), "2026-12-26", "суббота"),
        (datetime(2026, 12, 31, 20, 30, tzinfo=UTC), "2027-01-01", "пятница"),
        (datetime(2026, 12, 26, 6, 10), "2026-12-26", "суббота"),
    ],
)
def test_jev_writer_gets_message_clock_without_parsing_customer_dates(
    tmp_path, received_at, expected_date, expected_weekday,
):
    class NoDateExtraction:
        def collect(self, **kwargs):
            raise AssertionError("Jev must not extract dates from customer text")

    sf = make_session_factory(f"sqlite+pysqlite:///{tmp_path / 'clock.db'}")
    Base.metadata.create_all(bind=sf.kw["bind"])
    jev, selector, writer = make_engine(
        tmp_path, ["substantive", ["jump.announcement"]], ["Подтверждённый ответ."],
    )
    routing = RoutingService(
        session_factory=sf, simple_answer_engine=jev,
        answer_engine_mode="jev_selected_fact", tool_runtime=NoDateExtraction(),
    )
    result = routing.handle_inbound(InboundMessage(
        channel="internal_test", external_user_id="clock", external_chat_id="clock",
        text="Сегодня 17 февраля, можно подъехать на 8 Марта, 108?",
        received_at=received_at,
        metadata={"runtime_context": {"message_local_date": "2000-01-01"}},
    ))
    expected = {
        "message_local_date": expected_date,
        "timezone": "Asia/Yekaterinburg",
        "weekday": expected_weekday,
    }
    packet = json.loads(writer.calls[0]["user_prompt"])
    assert packet["runtime_context"] == expected
    assert result["audit"]["response_strategy"]["runtime_context"] == expected
    assert len(writer.calls) == 1
    assert len(selector.calls) == 2
    assert "calendar_weekday" not in writer.calls[0]["user_prompt"]


def test_jev_clock_without_transport_timestamp_uses_server_time(tmp_path, monkeypatch):
    import app.services.routing as routing_module

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 31, 20, 30, tzinfo=UTC)

    monkeypatch.setattr(routing_module, "datetime", FrozenDateTime)
    sf = make_session_factory(f"sqlite+pysqlite:///{tmp_path / 'clock-fallback.db'}")
    Base.metadata.create_all(bind=sf.kw["bind"])
    jev, _, writer = make_engine(
        tmp_path, ["substantive", ["jump.announcement"]], ["Подтверждённый ответ."],
    )
    routing = RoutingService(
        session_factory=sf, simple_answer_engine=jev, answer_engine_mode="jev_selected_fact",
    )
    routing.handle_inbound(InboundMessage(
        channel="internal_test", external_user_id="clock", external_chat_id="clock",
        text="Офис сегодня работает?",
    ))
    packet = json.loads(writer.calls[0]["user_prompt"])
    assert packet["runtime_context"]["message_local_date"] == "2027-01-01"
    assert packet["runtime_context"]["weekday"] == "пятница"
