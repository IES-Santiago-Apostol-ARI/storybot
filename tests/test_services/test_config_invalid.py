"""T11: the app must boot even when config.json holds invalid values.

A bad value only affects ITS OWN setting: it is discarded, its default is
used, and the reason is logged. The rest of the file is preserved. A correct
file within the limits changes nothing.
"""

import json
from pathlib import Path

import pytest

from app.config import ConfigManager, Settings

# field -> (min, max, default)
RANGE_FIELDS = {
    "led_count": (1, 150, 23),
    "led_max_brightness": (0.0, 1.0, 0.30),
    "led_gamma": (1.0, 5.0, 2.2),
    "led_breathe_period_s": (0.5, 60.0, 4.5),
    "tts_length_scale": (0.5, 3.0, 1.2),
}

COLOR_FIELDS = ("led_idle_color", "led_error_color", "led_accum_color")


@pytest.fixture
def config_file(tmp_path):
    return tmp_path / "config.json"


@pytest.fixture
def manager(config_file):
    return ConfigManager(config_path=config_file)


def _bad_values_for(field: str):
    """Wrong-type, out-of-range and non-finite values for a range field."""
    lo, hi, _ = RANGE_FIELDS[field]
    below_min = lo - 1 if lo > 0 else lo - 0.5
    return ["x", None, [], below_min, -3, hi + 1, float("nan"), float("inf")]


class TestOutOfRangeFallsBackToDefault:
    """(*) Test 1: each bad value yields that field's default."""

    @pytest.mark.parametrize(
        "field,bad",
        [(f, b) for f in sorted(RANGE_FIELDS) for b in _bad_values_for(f)],
    )
    def test_bad_value_uses_default(self, manager, config_file, field, bad):
        config_file.write_text(json.dumps({field: bad}))
        settings = manager.load()
        assert getattr(settings, field) == RANGE_FIELDS[field][2]


class TestGoodValuesSurvive:
    """(*) Test 2: good settings next to bad ones are preserved."""

    def test_good_values_kept_alongside_one_bad(self, manager, config_file):
        config_file.write_text(
            json.dumps(
                {
                    "led_count": "x",
                    "printer_bt_address": "AA:BB:CC:DD:EE:FF",
                    "tts_voice": "es_ES-glow_tenor",
                    "gpio_debounce_ms": 128,
                }
            )
        )
        settings = manager.load()
        assert settings.led_count == 23  # default for the bad field
        assert settings.printer_bt_address == "AA:BB:CC:DD:EE:FF"
        assert settings.tts_voice == "es_ES-glow_tenor"
        assert settings.gpio_debounce_ms == 128

    def test_two_bad_fields_at_once(self, manager, config_file):
        config_file.write_text(
            json.dumps(
                {
                    "led_count": -3,
                    "led_gamma": 0,
                    "tts_voice": "es_ES-glow_tenor",
                }
            )
        )
        settings = manager.load()
        assert settings.led_count == 23
        assert settings.led_gamma == 2.2
        assert settings.tts_voice == "es_ES-glow_tenor"


class TestColorPattern:
    """(*) Test 3: only #RRGGBB survives; anything else falls back."""

    @pytest.mark.parametrize(
        "bad", ["rojo", "#FFF", "#GG0000", "", "1A0F00", "#1A0F00\n"]
    )
    def test_bad_color_uses_default(self, manager, config_file, bad):
        config_file.write_text(json.dumps({"led_idle_color": bad}))
        settings = manager.load()
        assert settings.led_idle_color == "#1A0F00"

    @pytest.mark.parametrize("field", COLOR_FIELDS)
    def test_bad_color_per_field(self, manager, config_file, field):
        config_file.write_text(json.dumps({field: "rojo"}))
        settings = manager.load()
        assert getattr(settings, field) == Settings().model_dump()[field]

    def test_valid_lowercase_color_kept(self, manager, config_file):
        config_file.write_text(json.dumps({"led_idle_color": "#abcdef"}))
        settings = manager.load()
        assert settings.led_idle_color == "#abcdef"


class TestBoundariesKept:
    """Test 4: exact extremes of every range are preserved."""

    @pytest.mark.parametrize("field", sorted(RANGE_FIELDS))
    def test_min_and_max_kept(self, manager, config_file, field):
        lo, hi, _ = RANGE_FIELDS[field]
        config_file.write_text(json.dumps({field: lo}))
        assert getattr(manager.load(), field) == lo
        config_file.write_text(json.dumps({field: hi}))
        assert getattr(manager.reload(), field) == hi


class TestUnreadableFile:
    """(*) Test 5: unreadable / non-object files fall back without raising."""

    def test_non_utf8_bytes(self, manager, config_file):
        config_file.write_bytes(b'{"led_count": 5, "\xff\xfe bad": 1}')
        settings = manager.load()
        assert settings.led_count == 23  # defaults, no exception

    def test_oserror_on_read(self, manager, config_file, monkeypatch):
        config_file.write_text(json.dumps({"led_count": 5}))

        def boom(self, *args, **kwargs):
            raise OSError("simulated read failure")

        monkeypatch.setattr(Path, "read_text", boom)
        settings = manager.load()
        assert settings.led_count == 23

    @pytest.mark.parametrize("raw", ["[1]", "null", "3", '{"led_count": '])
    def test_non_object_or_truncated_json(self, manager, config_file, raw):
        config_file.write_text(raw)
        settings = manager.load()
        assert settings.led_count == 23


class TestLogging:
    """(*) Test 6: the log names field + reason, never the value, once per load."""

    def test_invalid_value_logged_once_without_value(
        self, manager, config_file, capsys
    ):
        config_file.write_text(json.dumps({"led_count": 999999}))
        manager.load()
        manager.load()  # cached: no second warning
        err = capsys.readouterr().err
        assert "config_invalid_value" in err
        assert "led_count" in err
        assert "999999" not in err
        assert err.count("config_invalid_value") == 1

    def test_unreadable_logged_with_reason(self, manager, config_file, capsys):
        config_file.write_text("[1]")
        manager.load()
        err = capsys.readouterr().err
        assert "config_unreadable" in err


class TestFileUntouchedOnLoad:
    """(*) Test 7: load() never rewrites the file; a later save keeps good values."""

    def test_load_does_not_rewrite_and_save_keeps_good_values(
        self, manager, config_file
    ):
        raw = json.dumps(
            {
                "led_count": "x",
                "printer_bt_name": "orig",
                "tts_voice": "es_ES-glow_tenor",
            }
        )
        config_file.write_text(raw)
        manager.load()
        assert config_file.read_text() == raw  # bytes untouched

        manager.save(manager.load().model_copy(update={"printer_bt_name": "X"}))
        data = json.loads(config_file.read_text())
        assert data["printer_bt_name"] == "X"
        assert data["tts_voice"] == "es_ES-glow_tenor"
        assert data["led_count"] == 23  # bad value replaced by its default


class TestAppBootsWithInvalidConfig:
    """(*) Test 8: lifespan + GET /api/stories work with a broken config.json."""

    def test_app_boots_and_serves_stories(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from app import config as config_mod
        from app.main import app
        from app.services.story_manager import StoryManager

        content = tmp_path / "content" / "stories"
        content.mkdir(parents=True)
        generated = tmp_path / "content" / "generated"
        generated.mkdir(parents=True)
        index = content / "stories.json"
        index.write_text(json.dumps({"version": 1, "stories": {}, "nfc_to_story": {}}))
        monkeypatch.setattr(StoryManager, "CONTENT_DIR", content)
        monkeypatch.setattr(StoryManager, "GENERATED_DIR", generated)
        monkeypatch.setattr(StoryManager, "INDEX_FILE", index)

        cfg = tmp_path / "config.json"
        cfg.write_text(
            json.dumps(
                {
                    "led_count": "x",
                    "led_gamma": -1,
                    "led_idle_color": "rojo",
                    "tts_voice": "es_ES-glow_tenor",
                }
            )
        )
        monkeypatch.setattr(config_mod, "_manager", ConfigManager(cfg))

        with TestClient(app) as c:
            resp = c.get("/api/stories")
            assert resp.status_code == 200
            assert resp.json()["total"] == 0
