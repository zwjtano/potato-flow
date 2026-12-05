import concurrent.futures
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


APP_ROOT = Path(__file__).resolve().parents[1] / "potatoflow-app"
sys.path.insert(0, str(APP_ROOT))

from modules.live_recorder_manager import LiveRecorderManager, RecorderConfigError  # noqa: E402
import modules.live_recorder_manager as recorder_module  # noqa: E402
import bridge  # noqa: E402


class LiveRecorderStatusTests(unittest.TestCase):
    def _symlink_or_skip(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege is unavailable")
            raise

    def setUp(self):
        self.rooms = [
            {
                "id": "aaaaaa111111",
                "name": "开播主播",
                "url": "https://www.douyu.com/100",
                "platform": "douyu",
            },
            {
                "id": "bbbbbb222222",
                "name": "离线主播",
                "url": "https://live.bilibili.com/200",
                "platform": "bilibili",
            },
        ]

    def test_default_recordings_directory_is_project_root_recordings(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module,
            "RECORDINGS_DIR",
            Path(temp) / "recordings",
        ), mock.patch(
            "modules.config_manager.load_config",
            return_value={"RECORDINGS_PATH": "recordings"},
        ), mock.patch.object(
            Path,
            "is_dir",
            return_value=False,
        ):
            self.assertEqual(
                recorder_module.recordings_dir(),
                Path(temp) / "recordings",
            )

    def test_fresh_macos_default_recordings_directory_uses_movies(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module.sys,
            "platform",
            "darwin",
        ), mock.patch.object(
            recorder_module,
            "WORKSPACE_ROOT",
            Path(temp) / "project",
        ), mock.patch.object(
            recorder_module.Path,
            "home",
            return_value=Path(temp) / "home",
        ):
            expected = Path(temp) / "home" / "Movies" / "PotatoFlow" / "recordings"
            self.assertEqual(recorder_module._default_recordings_dir(), expected)

    def test_macos_preserves_nonempty_legacy_recordings_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            legacy = root / "project" / "docker-data" / "recordings"
            legacy.mkdir(parents=True)
            (legacy / "existing.flv").write_bytes(b"recording")
            with mock.patch.object(
                recorder_module.sys,
                "platform",
                "darwin",
            ), mock.patch.object(
                recorder_module.os,
                "name",
                "posix",
            ), mock.patch.object(
                recorder_module,
                "WORKSPACE_ROOT",
                root / "project",
            ):
                self.assertEqual(recorder_module._default_recordings_dir(), legacy)

    def test_status_reports_recordings_disk_free_space(self):
        manager = LiveRecorderManager()
        usage = mock.Mock(
            total=500 * 1024 ** 3,
            used=376 * 1024 ** 3,
            free=124 * 1024 ** 3,
        )
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            manager,
            "_pid",
            return_value=None,
        ), mock.patch.object(
            recorder_module,
            "recordings_dir",
            return_value=Path(temp),
        ), mock.patch.object(
            recorder_module.shutil,
            "disk_usage",
            return_value=usage,
        ):
            status = manager.status()

        self.assertEqual(status["recordings_free_bytes"], 124 * 1024 ** 3)
        self.assertEqual(status["recordings_free_text"], "124.0 GB")
        self.assertEqual(status["recordings_total_text"], "500.0 GB")
        self.assertEqual(status["recordings_free_level"], "ok")

    def test_disk_free_space_level_warns_before_recordings_fill_disk(self):
        usage = mock.Mock(
            total=200 * 1024 ** 3,
            used=170 * 1024 ** 3,
            free=30 * 1024 ** 3,
        )
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module,
            "recordings_dir",
            return_value=Path(temp),
        ), mock.patch.object(
            recorder_module.shutil,
            "disk_usage",
            return_value=usage,
        ):
            status = recorder_module.recordings_disk_usage()

        self.assertEqual(status["recordings_free_level"], "warning")

    def test_live_recording_footer_refreshes_disk_space_without_reload(self):
        template = (APP_ROOT / "templates" / "live_recording.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('data-role="recordings-free"', template)
        self.assertIn('data-role="recordings-storage"', template)
        self.assertIn("payload.recordings_free_text", template)
        self.assertIn("recordingsFree.textContent", template)
        self.assertIn("payload.recordings_free_level", template)
        self.assertIn("window.setInterval(refreshLiveRecordingPage, 5000)", template)

    def test_ai_review_request_waits_for_completed_ai_without_arming_gate(self):
        manager = LiveRecorderManager()
        job = {
            "status": "processing",
            "record_only": False,
            "review_override": {},
            "stages": [{"key": "ai", "status": "running"}],
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager,
            "_store_pipeline_review_override",
        ) as store, mock.patch.object(manager, "pause_pipeline_job") as pause:
            with self.assertRaisesRegex(RecorderConfigError, "完成后才能直接介入"):
                manager.request_pipeline_ai_review("a" * 64)

        store.assert_not_called()
        pause.assert_not_called()

    def test_ai_review_request_pauses_after_ai_before_cover(self):
        manager = LiveRecorderManager()
        events = []
        job = {
            "status": "processing",
            "record_only": False,
            "review_override": {},
            "stages": [
                {"key": "ai", "status": "completed"},
                {"key": "cover_16x9", "status": "running"},
            ],
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager,
            "_store_pipeline_review_override",
            side_effect=lambda *_args: events.append("hold"),
        ) as store, mock.patch.object(
            manager,
            "pause_pipeline_job",
            side_effect=lambda *_args: events.append("pause") or True,
        ) as pause:
            result = manager.request_pipeline_ai_review("b" * 64)

        self.assertTrue(result["paused"])
        self.assertFalse(result["armed"])
        self.assertTrue(store.call_args.args[1]["hold_before_cover"])
        pause.assert_called_once_with("b" * 64)
        self.assertEqual(events, ["hold", "pause"])

    def test_ai_review_request_rejects_task_after_upload_has_started(self):
        manager = LiveRecorderManager()
        job = {
            "status": "processing",
            "record_only": False,
            "review_override": {},
            "stages": [
                {"key": "ai", "status": "completed"},
                {"key": "upload", "status": "running"},
            ],
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager, "_store_pipeline_review_override"
        ) as store, mock.patch.object(manager, "pause_pipeline_job") as pause:
            with self.assertRaisesRegex(RecorderConfigError, "投稿已经开始"):
                manager.request_pipeline_ai_review("b" * 64)

        store.assert_not_called()
        pause.assert_not_called()

    def test_pause_pipeline_job_is_idempotent_after_worker_observes_review_hold(self):
        manager = LiveRecorderManager()
        with mock.patch.object(
            manager,
            "pipeline_job",
            return_value={"status": "paused"},
        ), mock.patch.object(manager, "_terminate_pipeline_worker") as terminate:
            self.assertTrue(manager.pause_pipeline_job("c" * 64))
        terminate.assert_not_called()

    def test_failed_task_with_bvid_is_saved_as_published_preview(self):
        manager = LiveRecorderManager()
        job = {
            "status": "failed",
            "bvid": "BV1published",
            "record_only": False,
            "title": "原标题",
            "description": "原简介",
            "review_override": {},
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager,
            "_store_pipeline_review_override",
        ) as store:
            result = manager.save_pipeline_review(
                "d" * 64,
                title="修改后的标题",
                description="修改后的简介",
                tags=["录播"],
                partition_id="171",
            )

        self.assertTrue(result["pending_published_update"])
        self.assertFalse(result["hold_before_cover"])
        store.assert_called_once_with("d" * 64, result)

    def test_saving_failed_review_does_not_implicitly_pause_future_retry(self):
        manager = LiveRecorderManager()
        job = {
            "status": "failed",
            "bvid": "",
            "record_only": False,
            "title": "直播间回退标题",
            "description": "已有简介",
            "tags": ["录播"],
            "partition_id": "171",
            "review_override": {},
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager,
            "_store_pipeline_review_override",
        ) as store:
            result = manager.save_pipeline_review(
                "e" * 64,
                title="直播间回退标题",
                description="已有简介",
                tags=["录播"],
                partition_id="171",
            )

        self.assertFalse(result["hold_before_cover"])
        self.assertEqual(result["manual_review_fields"], [])
        store.assert_called_once_with("e" * 64, result)

    def test_saving_changed_title_records_only_explicitly_edited_field(self):
        manager = LiveRecorderManager()
        job = {
            "status": "failed",
            "bvid": "",
            "record_only": False,
            "title": "直播间回退标题",
            "description": "已有简介",
            "tags": ["录播"],
            "partition_id": "171",
            "review_override": {},
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            manager,
            "_store_pipeline_review_override",
        ):
            result = manager.save_pipeline_review(
                "f" * 64,
                title="人工修改标题",
                description="已有简介",
                tags=["录播"],
                partition_id="171",
            )

        self.assertFalse(result["hold_before_cover"])
        self.assertEqual(result["manual_review_fields"], ["title"])

    def test_continue_review_restores_hold_when_retry_launch_fails(self):
        manager = LiveRecorderManager()
        fingerprint = "8" * 64
        previous = {
            "title": "人工标题",
            "hold_before_cover": True,
            "updated_at": "before",
        }
        job = {
            "id": fingerprint,
            "status": "paused",
            "bvid": "",
            "review_override": previous,
        }
        with mock.patch.object(
            manager, "pipeline_job", return_value=job
        ), mock.patch.object(
            manager, "_store_pipeline_review_override"
        ) as store, mock.patch.object(
            manager,
            "retry_pipeline_job",
            side_effect=OSError("spawn failed"),
        ):
            with self.assertRaisesRegex(RecorderConfigError, "审核状态已恢复"):
                manager.continue_pipeline_ai_review(fingerprint)

        self.assertFalse(store.call_args_list[0].args[1]["hold_before_cover"])
        self.assertEqual(store.call_args_list[1].args, (fingerprint, previous))

    def test_published_metadata_result_and_review_commit_together(self):
        manager = LiveRecorderManager()
        fingerprint = "6" * 64
        job = {
            "id": fingerprint,
            "status": "completed",
            "bvid": "BV1done",
            "title": "原标题",
            "description": "原简介",
            "tags": ["录播"],
            "partition_id": "171",
            "result": {"bilibili": {"bvid": "BV1done", "aid": 123}},
            "review_override": {
                "title": "新标题",
                "description": "新简介",
                "pending_published_update": True,
            },
        }
        uploader = mock.Mock()
        uploader.update_uploaded_metadata.return_value = (
            True,
            {"bvid": "BV1done", "aid": 123, "part_count": 1},
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute(
                    "CREATE TABLE uploads (fingerprint TEXT PRIMARY KEY, result_json TEXT, updated_at TEXT)"
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, '{}', 'old')",
                    (fingerprint,),
                )
            with mock.patch.object(
                manager, "pipeline_job", return_value=job
            ), mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch(
                "modules.bilibili_uploader.BilibiliUploader",
                return_value=uploader,
            ), mock.patch(
                "modules.bilibili_accounts.resolve_account",
                return_value={"cookies_path": "cookies.json"},
            ), mock.patch(
                "modules.bilibili_accounts.resolve_cookie_path",
                return_value=Path(temp_dir) / "cookies.json",
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={},
            ):
                metadata = manager.update_published_metadata(fingerprint)

            with closing(sqlite3.connect(state_path)) as db:
                stored_result = json.loads(
                    db.execute(
                        "SELECT result_json FROM uploads WHERE fingerprint=?",
                        (fingerprint,),
                    ).fetchone()[0]
                )
                stored_review = json.loads(
                    db.execute(
                        "SELECT metadata_json FROM recording_review_overrides WHERE fingerprint=?",
                        (fingerprint,),
                    ).fetchone()[0]
                )

        self.assertEqual(stored_result["bilibili"]["part_count"], 1)
        self.assertFalse(stored_review["pending_published_update"])
        self.assertEqual(metadata, stored_review)

    def test_review_cover_restores_previous_file_when_database_save_fails(self):
        manager = LiveRecorderManager()
        fingerprint = "1" * 64
        with tempfile.TemporaryDirectory() as temp:
            artifacts = Path(temp) / "artifacts"
            cover_dir = artifacts / fingerprint[:16]
            cover_dir.mkdir(parents=True)
            previous_cover = cover_dir / "manual-review-cover-16x9.jpg"
            previous_cover.write_bytes(b"previous-cover")
            upload = mock.Mock(filename="replacement.jpg")
            upload.save.side_effect = lambda path: Path(path).write_bytes(b"new-cover")
            job = {
                "status": "failed",
                "bvid": "",
                "record_only": False,
                "title": "原标题",
                "description": "原简介",
                "tags": ["录播"],
                "partition_id": "171",
                "review_override": {"cover_path": str(previous_cover)},
            }

            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_recording_file_roots",
                return_value={"artifacts": artifacts},
            ), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
                side_effect=sqlite3.OperationalError("database busy"),
            ):
                with self.assertRaisesRegex(RecorderConfigError, "保存审核信息失败"):
                    manager.save_pipeline_review(
                        fingerprint,
                        title="原标题",
                        description="原简介",
                        tags=["录播"],
                        partition_id="171",
                        cover_file=upload,
                    )

            self.assertEqual(previous_cover.read_bytes(), b"previous-cover")
            self.assertEqual(list(cover_dir.glob(".*")), [])

    def test_pre_upload_review_rejects_cover_generation(self):
        manager = LiveRecorderManager()
        job = {
            "status": "paused",
            "record_only": False,
            "review_override": {"hold_before_cover": True},
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job):
            with self.assertRaisesRegex(RecorderConfigError, "投稿前审核阶段不会生图"):
                manager.regenerate_published_metadata("c" * 64, {"cover"})

    def test_published_description_regeneration_reuses_xml_timeline_pipeline(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            xml = root / "recording.xml"
            video.write_bytes(b"video")
            xml.write_text("<i><d p=\"20,1,25,1\">高能事件</d></i>", encoding="utf-8")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "原标题",
                "description": "原简介\n\n重要时间点\n00:12 原事件",
                "tags": ["录播"],
                "partition_id": "171",
                "duration_seconds": 60,
                "result": {"video_duration_seconds": 60.5},
                "stages": [
                    {"key": "ass", "details": {"danmaku_xml": str(xml), "video_duration_seconds": 60.5}},
                    {"key": "live_stats", "details": {"stats_summary": "直播数据"}},
                    {"key": "xml_identity", "details": {"streamer_hero": "噬魂鬼"}},
                    {"key": "ai", "details": {"title_topic": "原主题"}},
                ],
            }
            generated = "新简介\n\n重要时间点\n00:12 高能事件"
            expected_description = generated + "\n直播数据"
            stored = {}
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
                side_effect=lambda _fingerprint, metadata: stored.update(metadata),
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={"ai_danmaku_summary_enabled": True},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "07-31", "live_title": "直播"},
            ), mock.patch(
                "bridge.parse_danmaku_xml",
                return_value=[mock.Mock(time=20.0, text="高能事件")],
            ), mock.patch(
                "bridge.generate_danmaku_metadata_with_ai",
                return_value=(generated, "新主题"),
            ) as generate:
                result = manager.regenerate_published_metadata("a" * 64, {"description"})

        self.assertEqual(result["description"], expected_description)
        self.assertEqual(stored["description"], expected_description)
        self.assertTrue(result["pending_published_update"])
        self.assertEqual(generate.call_args.args[1], "")
        self.assertEqual(generate.call_args.args[3]["live_stats"], "直播数据")
        self.assertEqual(generate.call_args.args[3]["game"]["hero"], "噬魂鬼")
        self.assertEqual(generate.call_args.args[4], 60.5)

    def test_published_regeneration_preserves_segmented_gsi_for_text_and_cover(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            xml = root / "recording.xml"
            video.write_bytes(b"video")
            xml.write_text("<i><d p=\"20,1,25,1\">团战</d></i>", encoding="utf-8")
            segments = [
                {
                    "start_seconds": 0,
                    "end_seconds": 1200,
                    "hero": "风暴之灵",
                    "items": ["紫怨", "魔瓶"],
                    "identity_source": "gsi_explicit_hero_segment:http",
                },
                {
                    "start_seconds": 1400,
                    "end_seconds": 3500,
                    "hero": "玛西",
                    "items": ["黑皇杖", "漩涡"],
                    "identity_source": "gsi_explicit_hero_segment:http",
                },
            ]
            generated_description = "48:09 川神玛西使用黑皇杖接团"
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "原标题｜08-07 02:05",
                "description": "48:09 玛西团战",
                "tags": [],
                "partition_id": "171",
                "room_name": "叫我老陈就好了",
                "result": {"video_duration_seconds": 3600},
                "stages": [
                    {"key": "ass", "details": {"danmaku_xml": str(xml)}},
                    {"key": "xml_identity", "details": {"game_segments": segments}},
                ],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(return_value={
                "title_topic": "川神用玛西黑皇杖接团后完成反打",
                "cover_text": "玛西黑皇杖接团",
                "coverage_mode": "sparse",
                "selected_timeline_indexes": [0],
            })
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock()

            def generate_cover(**kwargs):
                kwargs["output_path"].parent.mkdir(parents=True, exist_ok=True)
                kwargs["output_path"].write_bytes(b"cover")
                return kwargs["output_path"], {"ok": True}

            with mock.patch.dict(
                sys.modules, {"modules.ai_enhancer": ai_enhancer}
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_store_pipeline_review_override"
            ), mock.patch.object(
                manager, "_recording_file_roots", return_value={"artifacts": root / "artifacts"}
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test", "OPENAI_IMAGE_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config", return_value={"douyu_stats_enabled": True}
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "叫我老陈就好了", "date": "08-07 02:05"},
            ), mock.patch(
                "bridge.parse_danmaku_xml",
                return_value=[mock.Mock(time=2889.0, text="团战")],
            ), mock.patch(
                "bridge.generate_danmaku_metadata_with_ai",
                return_value=(generated_description, "川神玛西使用黑皇杖接团"),
            ) as generate_text, mock.patch(
                "bridge.render_metadata",
                side_effect=lambda _video, _cfg, ai_topic="": (
                    f"{ai_topic}｜08-07 02:05", "", []
                ),
            ), mock.patch(
                "bridge.generate_recording_cover_with_ai", side_effect=generate_cover
            ) as generate_image:
                result = manager.regenerate_published_metadata(
                    "a" * 64,
                    {"title", "description", "cover"},
                )

        grounding = generate_text.call_args.args[3]
        self.assertEqual(grounding["game_segments"], segments)
        self.assertIn("玛西", result["title"])
        self.assertNotEqual(result["title"], job["title"])
        title_payload = ai_enhancer._request_json_object.call_args.kwargs["payload"]
        self.assertNotIn("current_description", title_payload)
        self.assertEqual(title_payload["verified_timeline"], bridge.timeline_lines(generated_description))
        self.assertTrue(ai_enhancer._request_json_object.call_args.kwargs["system_prompt"].startswith(
            bridge.DEFAULT_RECORDING_TITLE_AI_PROMPT
        ))
        self.assertEqual(title_payload["verified_live_context"]["game_segments"], segments)
        self.assertEqual(generate_image.call_count, 2)
        for call in generate_image.call_args_list:
            self.assertEqual(call.kwargs["game_context"]["hero"], "玛西")
            self.assertEqual(call.kwargs["game_context"]["items"], ["黑皇杖", "漩涡"])
            self.assertTrue(call.kwargs["game_context_locked"])

    def test_published_description_regeneration_recovers_historical_live_stats(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            xml = root / "recording.xml"
            video.write_bytes(b"video")
            xml.write_text("<i><d p=\"20,1,25,1\">高能事件</d></i>", encoding="utf-8")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "原标题",
                "description": "原简介",
                "tags": [],
                "partition_id": "171",
                "stages": [
                    {"key": "ass", "details": {"danmaku_xml": str(xml)}},
                    {"key": "live_stats", "details": {}},
                ],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={
                    "ai_danmaku_summary_enabled": True,
                    "douyu_stats_enabled": True,
                    "douyu_stats_append_description": True,
                },
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "07-31", "live_title": "直播"},
            ), mock.patch(
                "bridge.parse_danmaku_xml",
                return_value=[mock.Mock(time=20.0, text="高能事件")],
            ), mock.patch(
                "modules.douyu_stats_formatter.get_stats_for_description",
                return_value="💬 高能弹幕 ×1 | 300元",
            ) as stats, mock.patch(
                "bridge.generate_danmaku_metadata_with_ai",
                return_value=("新简介\n\n重要时间点\n00:12 高能事件", "新主题"),
            ) as generate:
                result = manager.regenerate_published_metadata("a" * 64, {"description"})

        stats.assert_called_once_with(str(video.parent))
        self.assertTrue(result["description"].endswith("\n💬 高能弹幕 ×1 | 300元"))
        self.assertEqual(
            generate.call_args.args[3]["live_stats"],
            "💬 高能弹幕 ×1 | 300元",
        )
        self.assertTrue(store.called)

    def test_published_description_regeneration_keeps_old_copy_without_verified_timeline(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            xml = root / "recording.xml"
            video.write_bytes(b"video")
            xml.write_text("<i><d p=\"20,1,25,1\">事件</d></i>", encoding="utf-8")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "原标题",
                "description": "原简介\n\n重要时间点\n00:12 原事件",
                "tags": [],
                "partition_id": "171",
                "stages": [{"key": "ass", "details": {"danmaku_xml": str(xml)}}],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={"ai_danmaku_summary_enabled": True},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "07-31", "live_title": "直播"},
            ), mock.patch(
                "bridge.parse_danmaku_xml",
                return_value=[mock.Mock(time=20.0, text="事件")],
            ), mock.patch(
                "bridge.generate_danmaku_metadata_with_ai",
                return_value=("只有普通简介，没有时间点", "新主题"),
            ):
                with self.assertRaisesRegex(RecorderConfigError, "保留原简介"):
                    manager.regenerate_published_metadata("a" * 64, {"description"})

        store.assert_not_called()

    def test_title_regeneration_retries_when_ai_returns_current_title(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "recording.flv"
            video.write_bytes(b"video")
            current_topic = "YYF强行开团团灭后复盘怪队友不能4v5"
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": f"{current_topic}｜08-01 20:01",
                "description": "重新生成后的简介和时间点",
                "tags": ["YYF"],
                "partition_id": "171",
                "room_name": "yyfyyf",
                "review_override": {
                    "ai_title_topic": "简介生成的新主题",
                },
                "stages": [
                    {"key": "ai", "details": {"title_topic": "陪伴每一天"}},
                ],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(side_effect=[
                {"title_topic": current_topic},
                {"title_topic": "这是一个超过四十八个字符而且必须重新生成不能直接从中间截断的完整标题句子，还包含更多背景转折以及最终结果"},
                {"title_topic": "30分钟豪言反噬遭一轮游"},
            ])
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock(return_value=object())

            with mock.patch.dict(
                sys.modules,
                {"modules.ai_enhancer": ai_enhancer},
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "08-01", "live_title": "直播"},
            ), mock.patch(
                "bridge.render_metadata",
                side_effect=lambda _video, _cfg, ai_topic="": (
                    f"{ai_topic}｜08-01 20:01",
                    "",
                    [],
                ),
            ):
                result = manager.regenerate_published_metadata("a" * 64, {"title"})

        self.assertEqual(ai_enhancer._request_json_object.call_count, 3)
        first_payload = ai_enhancer._request_json_object.call_args_list[0].kwargs["payload"]
        retry_payload = ai_enhancer._request_json_object.call_args_list[1].kwargs["payload"]
        length_retry_payload = ai_enhancer._request_json_object.call_args_list[2].kwargs["payload"]
        self.assertEqual(first_payload["previous_topic"], "简介生成的新主题")
        self.assertTrue(first_payload["must_differ_from_current_title"])
        self.assertEqual(first_payload["streamer_participation"]["mode"], "unknown")
        self.assertFalse(first_payload["streamer_participation"]["gameplay_verified"])
        self.assertEqual(first_payload["verified_streamer_game"], {})
        self.assertEqual(
            retry_payload["rejected_title_topic"],
            "强行开团团灭后复盘怪队友不能4v5",
        )
        self.assertGreater(
            len(length_retry_payload["rejected_title_topic"]),
            bridge.RECORDING_TITLE_TOPIC_LIMIT,
        )
        self.assertEqual(
            result["title"],
            "30分钟豪言反噬遭一轮游｜08-01 20:01",
        )
        self.assertEqual(
            result["ai_title_topic"],
            "30分钟豪言反噬遭一轮游",
        )
        store.assert_called_once_with("a" * 64, result)

    def test_long_recording_title_retries_until_it_covers_distinct_stages(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "recording.flv"
            video.write_bytes(b"video")
            timeline = "\n".join(
                f"{minute:02d}:00 第{index}个已验证事件包含具体动作和结果"
                for index, minute in enumerate((0, 8, 16, 24, 32, 40, 48, 56))
            )
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "旧标题｜08-06 19:24",
                "description": timeline,
                "tags": [],
                "partition_id": "17",
                "room_name": "yyfyyf",
                "result": {"video_duration_seconds": 3600},
                "stages": [],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(side_effect=[
                {"title_topic": "误删入口让圣物消失", "selected_timeline_indexes": [4]},
                {
                    "title_topic": "负六百魔伤仍选魔法技能，随后误删入口导致圣物彻底消失",
                    "selected_timeline_indexes": [4, 5],
                },
                {
                    "title_topic": "飞升后卡等级又误删入口，负六百魔伤仍坚持选择魔法技能",
                    "selected_timeline_indexes": [2, 7],
                },
            ])
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock(return_value=object())

            with mock.patch.dict(
                sys.modules, {"modules.ai_enhancer": ai_enhancer}
            ), mock.patch.object(
                manager, "pipeline_job", return_value=job
            ), mock.patch.object(
                manager, "_store_pipeline_review_override"
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config", return_value={}
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "08-06", "live_title": "直播"},
            ), mock.patch(
                "bridge.render_metadata",
                side_effect=lambda _video, _cfg, ai_topic="": (
                    f"{ai_topic}｜08-06 19:24", "", []
                ),
            ):
                result = manager.regenerate_published_metadata("a" * 64, {"title"})

        self.assertEqual(ai_enhancer._request_json_object.call_count, 3)
        self.assertEqual(
            ai_enhancer._request_json_object.call_args_list[1].kwargs["payload"][
                "rejected_title_reason"
            ],
            "长录播标题只覆盖一个过短的微小节点",
        )
        self.assertEqual(
            ai_enhancer._request_json_object.call_args_list[2].kwargs["payload"][
                "rejected_title_reason"
            ],
            "长录播标题没有跨阶段时间点支撑",
        )
        self.assertIn("负六百魔伤仍坚持选择魔法技能", result["title"])
        store.assert_called_once_with("a" * 64, result)

    def test_title_regeneration_removes_room_discussion_label_filler(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "recording.flv"
            video.write_bytes(b"video")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "旧标题｜08-06 18:36",
                "description": "28:56 小哈尼跑到第三圈已经完成套圈，弹幕紧盯后程悬念。",
                "tags": [],
                "partition_id": "17",
                "room_name": "国民大舅哥",
                "result": {"video_duration_seconds": 1200},
                "stages": [],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(return_value={
                "title_topic": (
                    "国民大舅哥直播间热议直播间讨论半马接力："
                    "小哈尼三圈完成套圈，弹幕紧盯后程悬念"
                ),
                "coverage_mode": "sparse",
                "selected_timeline_indexes": [0],
            })
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock(return_value=object())

            with mock.patch.dict(
                sys.modules, {"modules.ai_enhancer": ai_enhancer}
            ), mock.patch.object(
                manager, "pipeline_job", return_value=job
            ), mock.patch.object(
                manager, "_store_pipeline_review_override"
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config", return_value={}
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={
                    "streamer": "国民大舅哥",
                    "date": "08-06 18:36",
                    "live_title": "直播",
                },
            ), mock.patch(
                "bridge.render_metadata",
                side_effect=lambda _video, _cfg, ai_topic="": (
                    f"{ai_topic}｜08-06 18:36", "", []
                ),
            ):
                result = manager.regenerate_published_metadata("a" * 64, {"title"})

        self.assertEqual(
            result["ai_title_topic"],
            "半马接力：小哈尼三圈完成套圈，弹幕紧盯后程悬念",
        )
        self.assertNotIn("直播间热议", result["title"])
        store.assert_called_once_with("a" * 64, result)

    def test_title_only_regeneration_preserves_spectating_boundary(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "recording.flv"
            video.write_bytes(b"video")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "旧标题｜08-04 20:39",
                "description": "24:12 YYF观战决赛，弹幕讨论DP与蓝猫的中路对线",
                "tags": ["YYF"],
                "partition_id": "171",
                "room_name": "YYF",
                "stages": [
                    {"key": "xml_identity", "details": {"outcome": "no_data"}},
                ],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(
                return_value={"title_topic": "老蔡三角区跳吼，马甲首夺高导冠军"}
            )
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock(return_value=object())

            with mock.patch.dict(
                sys.modules, {"modules.ai_enhancer": ai_enhancer}
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_store_pipeline_review_override"
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config", return_value={}
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "08-04", "live_title": "直播"},
            ), mock.patch(
                "bridge.render_metadata",
                side_effect=lambda _video, _cfg, ai_topic="": (
                    f"{ai_topic}｜08-04 20:39", "", []
                ),
            ):
                result = manager.regenerate_published_metadata("a" * 64, {"title"})

        payload = ai_enhancer._request_json_object.call_args.kwargs["payload"]
        self.assertEqual(payload["streamer_participation"]["mode"], "spectating")
        self.assertFalse(payload["streamer_participation"]["gameplay_verified"])
        self.assertEqual(payload["verified_streamer_game"], {})
        self.assertEqual(
            result["title"],
            "YYF观战老蔡三角区跳吼，马甲首夺高导冠军｜08-04 20:39",
        )

    def test_title_regeneration_keeps_current_title_after_three_identical_results(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "recording.flv"
            video.write_bytes(b"video")
            current_topic = "YYF强行开团团灭后复盘怪队友不能4v5"
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": f"{current_topic}｜08-01 20:01",
                "description": "简介",
                "tags": [],
                "partition_id": "171",
                "room_name": "yyfyyf",
                "stages": [],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock(
                return_value={"title_topic": current_topic}
            )
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock(return_value=object())

            with mock.patch.dict(
                sys.modules,
                {"modules.ai_enhancer": ai_enhancer},
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "YYF", "date": "08-01", "live_title": "直播"},
            ):
                with self.assertRaisesRegex(RecorderConfigError, "保留原标题"):
                    manager.regenerate_published_metadata("a" * 64, {"title"})

        self.assertEqual(ai_enhancer._request_json_object.call_count, 3)
        store.assert_not_called()

    def test_4x3_cover_regeneration_uses_reviewed_title_and_only_updates_4x3(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            video.write_bytes(b"video")
            stats = "——— 直播数据 ———\n🎁 礼物合计 600元"
            title = "YYF蓝猫残局送人头转小黑复健失败｜08-01 14:39"
            body = "直播开场承接蓝猫残局，随后转小黑复健。"
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": title,
                "description": f"{stats}\n\n{body}",
                "tags": ["YYF"],
                "partition_id": "171",
                "room_name": "yyfyyf",
                "review_override": {},
                "stages": [
                    {"key": "live_stats", "details": {"stats_summary": stats}},
                    {
                        "key": "xml_identity",
                        "details": {
                            "streamer_hero": "帕吉",
                            "streamer_items": ["闪烁匕首"],
                            "identity_source": "xml_dominant_mention",
                        },
                    },
                    {"key": "ai", "details": {"title_topic": "陪伴每一天"}},
                ],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock()
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock()

            def generate_cover(**kwargs):
                kwargs["output_path"].parent.mkdir(parents=True, exist_ok=True)
                kwargs["output_path"].write_bytes(b"cover")
                return (
                    kwargs["output_path"],
                    {
                        "ai_cover_generated": True,
                        "target_size": kwargs["target_size"],
                    },
                )

            with mock.patch.dict(
                sys.modules,
                {"modules.ai_enhancer": ai_enhancer},
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch.object(
                manager,
                "_recording_file_roots",
                return_value={"artifacts": root / "artifacts"},
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_IMAGE_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "yyfyyf", "date": "08-01", "live_title": "直播"},
            ), mock.patch(
                "bridge.generate_recording_cover_with_ai",
                side_effect=generate_cover,
            ) as generate:
                result = manager.regenerate_published_metadata(
                    "a" * 64,
                    {"cover_4x3"},
                )

        self.assertEqual(generate.call_count, 1)
        for call in generate.call_args_list:
            self.assertIn("蓝猫残局送人头", call.kwargs["ai_topic"])
            self.assertNotIn("陪伴每一天", call.kwargs["ai_topic"])
            self.assertEqual(call.kwargs["description"], body)
            self.assertIsNone(call.kwargs["game_context"])
            self.assertTrue(call.kwargs["game_context_locked"])
        self.assertEqual(
            [call.kwargs["target_size"] for call in generate.call_args_list],
            [(1600, 1200)],
        )
        self.assertTrue(generate.call_args_list[0].kwargs["output_path"].name.startswith(
            ".ai_cover_4x3-"
        ))
        self.assertEqual(result["title"], title)
        self.assertEqual(result["ai_regenerated_fields"], ["cover_4x3"])
        self.assertIsNone(result["cover_path"])
        self.assertTrue(result["cover43_path"].endswith("ai_cover_4x3.jpg"))
        self.assertTrue(result["pending_published_update"])
        self.assertEqual(result["ai_cover_details"]["4x3"]["target_size"], (1600, 1200))
        store.assert_called_once_with("a" * 64, result)

    def test_cover_regeneration_after_title_update_never_reuses_original_title(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            video.write_bytes(b"video")
            original_title = "陪伴每一天｜08-01 23:07"
            regenerated_title = "YYF虚空出装遭弹幕质疑｜08-01 23:07"
            regenerated_description = "YYF使用虚空假面时的出装选择引发弹幕讨论。"
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                # Simulate a stale top-level upload record after the title and
                # description preview have already been regenerated.
                "title": original_title,
                "description": "原始简介",
                "tags": ["YYF"],
                "partition_id": "171",
                "room_name": "yyfyyf",
                "review_override": {
                    "title": regenerated_title,
                    "description": regenerated_description,
                    "ai_title_topic": "虚空出装遭弹幕质疑",
                },
                "stages": [
                    {"key": "ai", "details": {"title_topic": "陪伴每一天"}},
                ],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock()
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock()

            def generate_cover(**kwargs):
                kwargs["output_path"].parent.mkdir(parents=True, exist_ok=True)
                kwargs["output_path"].write_bytes(b"cover")
                return kwargs["output_path"], {"ai_cover_generated": True}

            with mock.patch.dict(
                sys.modules,
                {"modules.ai_enhancer": ai_enhancer},
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch.object(
                manager,
                "_recording_file_roots",
                return_value={"artifacts": root / "artifacts"},
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_IMAGE_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "yyfyyf", "date": "08-01", "live_title": "直播"},
            ), mock.patch(
                "bridge.generate_recording_cover_with_ai",
                side_effect=generate_cover,
            ) as generate:
                result = manager.regenerate_published_metadata("a" * 64, {"cover"})

        self.assertEqual(generate.call_count, 2)
        for call in generate.call_args_list:
            self.assertEqual(call.kwargs["title"], regenerated_title)
            self.assertIn("虚空出装遭弹幕质疑", call.kwargs["ai_topic"])
            self.assertNotIn("陪伴每一天", call.kwargs["ai_topic"])
            self.assertEqual(call.kwargs["description"], regenerated_description)
        self.assertEqual(result["title"], regenerated_title)
        self.assertEqual(result["description"], regenerated_description)
        self.assertEqual(result["ai_title_topic"], "虚空出装遭弹幕质疑")
        store.assert_called_once_with("a" * 64, result)

    def test_16x9_cover_regeneration_does_not_touch_4x3_variant(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "recording.flv"
            old_cover = root / "artifacts" / ("a" * 16) / "ai_cover_16x9.jpg"
            old_cover43 = root / "artifacts" / ("a" * 16) / "ai_cover_4x3.jpg"
            video.write_bytes(b"video")
            old_cover.parent.mkdir(parents=True)
            old_cover.write_bytes(b"old-16x9")
            old_cover43.write_bytes(b"old-4x3")
            job = {
                "status": "completed",
                "bvid": "BV1test",
                "video_path": str(video),
                "title": "YYF蓝猫残局送人头｜08-01 14:39",
                "description": "正文",
                "tags": ["YYF"],
                "partition_id": "171",
                "room_name": "yyfyyf",
                "review_override": {
                    "cover_path": str(old_cover),
                    "cover43_path": str(old_cover43),
                },
                "stages": [],
            }
            ai_enhancer = mock.Mock()
            ai_enhancer._request_json_object = mock.Mock()
            ai_enhancer.generate_video_tags = mock.Mock()
            ai_enhancer.get_openai_client = mock.Mock()

            def generate_cover(**kwargs):
                kwargs["output_path"].parent.mkdir(parents=True, exist_ok=True)
                kwargs["output_path"].write_bytes(b"new-16x9")
                return kwargs["output_path"], {"ai_cover_generated": True}

            with mock.patch.dict(
                sys.modules,
                {"modules.ai_enhancer": ai_enhancer},
            ), mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager,
                "_store_pipeline_review_override",
            ) as store, mock.patch.object(
                manager,
                "_recording_file_roots",
                return_value={"artifacts": root / "artifacts"},
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value={"OPENAI_IMAGE_API_KEY": "test"},
            ), mock.patch("bridge.load_config", return_value={}), mock.patch(
                "bridge.effective_config",
                return_value={"douyu_stats_enabled": False},
            ), mock.patch(
                "bridge.recording_metadata_values",
                return_value={"streamer": "yyfyyf", "date": "08-01", "live_title": "直播"},
            ), mock.patch(
                "bridge.generate_recording_cover_with_ai",
                side_effect=generate_cover,
            ) as generate:
                result = manager.regenerate_published_metadata(
                    "a" * 64,
                    {"cover_16x9"},
                )

            self.assertEqual(generate.call_count, 1)
            self.assertEqual(generate.call_args.kwargs["target_size"], (1920, 1080))
            self.assertEqual(old_cover.read_bytes(), b"new-16x9")
            self.assertEqual(old_cover43.read_bytes(), b"old-4x3")
            self.assertEqual(list(old_cover.parent.glob(".ai_cover-*")), [])
            self.assertEqual(result["cover_path"], str(old_cover))
            self.assertEqual(result["cover43_path"], str(old_cover43))
            self.assertEqual(result["ai_regenerated_fields"], ["cover_16x9"])
            self.assertEqual(result["ai_cover_regeneration_errors"], [])
            store.assert_called_once_with("a" * 64, result)

    @unittest.skipIf(os.name == "nt", "Docker mount discovery is POSIX-only")
    def test_default_recordings_directory_uses_docker_mount_when_available(self):
        with mock.patch(
            "modules.config_manager.load_config",
            return_value={"RECORDINGS_PATH": "recordings"},
        ), mock.patch.object(
            Path,
            "is_dir",
            autospec=True,
            side_effect=lambda path: str(path) == "/data/recordings",
        ):
            self.assertEqual(
                recorder_module.recordings_dir(),
                Path("/data/recordings"),
            )

    def test_custom_relative_recordings_directory_resolves_from_workspace(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module,
            "WORKSPACE_ROOT",
            Path(temp),
        ), mock.patch(
            "modules.config_manager.load_config",
            return_value={"RECORDINGS_PATH": "media/live"},
        ):
            expected = (Path(temp) / "media" / "live").resolve()
            self.assertEqual(recorder_module.recordings_dir(), expected)
            self.assertEqual(
                recorder_module.validate_recordings_dir("media/live"),
                expected,
            )
            self.assertTrue(expected.is_dir())

    def test_atomic_json_writes_through_persistent_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data_dir = root / "data"
            app_dir = root / "app"
            data_dir.mkdir()
            app_dir.mkdir()
            target = data_dir / "bridge.config.json"
            target.write_text("{}", encoding="utf-8")
            link = app_dir / "bridge.config.json"
            self._symlink_or_skip(link, target)

            recorder_module._atomic_json(link, {"enabled": True})

            self.assertTrue(link.is_symlink())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"enabled": True})
            self.assertFalse((app_dir / "bridge.config.json.tmp").exists())

    def test_room_prompt_overrides_are_saved_per_room(self):
        manager = LiveRecorderManager()
        rooms = [dict(item) for item in self.rooms]
        with mock.patch.object(manager, "list_rooms", return_value=rooms), mock.patch.object(
            manager,
            "_sync_bridge_profiles",
        ) as sync_profiles, mock.patch.object(
            recorder_module,
            "_atomic_json",
        ) as atomic_json:
            saved = manager.save_room_prompts(
                "aaaaaa111111",
                title_prompt="突出关键英雄",
                description_prompt="按时间顺序总结",
                cover_prompt="使用蓝紫色",
                reaction_delay_seconds="12",
            )

        self.assertEqual(saved["ai_title_prompt"], "突出关键英雄")
        self.assertEqual(saved["ai_description_prompt"], "按时间顺序总结")
        self.assertEqual(saved["ai_cover_prompt"], "使用蓝紫色")
        self.assertEqual(saved["ai_danmaku_reaction_delay_seconds"], 12)
        persisted_rooms = atomic_json.call_args.args[1]
        self.assertNotIn("ai_title_prompt", persisted_rooms[1])
        sync_profiles.assert_called_once_with(persisted_rooms)

    def test_room_reaction_delay_rejects_out_of_range_value(self):
        manager = LiveRecorderManager()
        with mock.patch.object(manager, "list_rooms", return_value=[dict(self.rooms[0])]):
            with self.assertRaisesRegex(RecorderConfigError, "0 到 60 秒"):
                manager.save_room_prompts(
                    "aaaaaa111111",
                    reaction_delay_seconds="61",
                )

    def test_room_prompt_defaults_are_available_to_ui(self):
        defaults = LiveRecorderManager.recording_prompt_defaults()

        self.assertEqual(set(defaults), {"title", "description", "cover"})
        self.assertEqual(defaults["title"], bridge.DEFAULT_RECORDING_TITLE_AI_PROMPT)
        self.assertEqual(defaults["description"], bridge.DEFAULT_RECORDING_DESCRIPTION_AI_PROMPT)
        self.assertEqual(defaults["cover"], bridge.DEFAULT_RECORDING_COVER_AI_PROMPT)
        self.assertNotIn("DOTA2", defaults["cover"])
        self.assertNotIn("封面人物底稿", defaults["cover"])

    def test_global_recording_prompts_fall_back_to_builtin_per_field(self):
        builtins = LiveRecorderManager.recording_prompt_defaults()

        effective = LiveRecorderManager.effective_recording_prompt_defaults({
            "RECORDING_AI_TITLE_PROMPT": "全局标题要求",
            "RECORDING_AI_DESCRIPTION_PROMPT": "",
            "RECORDING_AI_COVER_PROMPT": "全局封面要求",
        })

        self.assertEqual(effective["title"], "全局标题要求")
        self.assertEqual(effective["description"], builtins["description"])
        self.assertEqual(effective["cover"], "全局封面要求")

    def test_room_can_upload_and_restore_custom_cover_reference(self):
        manager = LiveRecorderManager()
        rooms = [dict(item) for item in self.rooms]
        upload = mock.Mock()
        upload.filename = "character.png"
        upload.save.side_effect = lambda path: Path(path).write_bytes(b"image-bytes")

        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module,
            "ROOM_REFERENCE_DIR",
            Path(temp),
        ), mock.patch.object(
            manager,
            "list_rooms",
            return_value=rooms,
        ), mock.patch.object(
            manager,
            "_sync_bridge_profiles",
        ), mock.patch.object(
            recorder_module,
            "_atomic_json",
        ):
            saved = manager.save_room_prompts(
                "aaaaaa111111",
                cover_reference_file=upload,
                cover_reference_suffix=".png",
            )
            reference_path, reference_kind = manager.room_cover_reference(
                "aaaaaa111111"
            )

            self.assertEqual(saved["cover_reference_file"], "aaaaaa111111.png")
            self.assertEqual(reference_kind, "custom")
            self.assertEqual(reference_path, Path(temp) / "aaaaaa111111.png")

            restored = manager.save_room_prompts(
                "aaaaaa111111",
                restore_cover_reference=True,
            )
            self.assertNotIn("cover_reference_file", restored)
            self.assertFalse((Path(temp) / "aaaaaa111111.png").exists())


    def test_resolves_bilibili_streamer_name_avatar_and_real_room_id(self):
        manager = LiveRecorderManager()
        room_response = {
            "code": 0,
            "data": {
                "uid": 123,
                "room_id": 456,
                "title": "今晚歌回",
            },
        }
        master_response = {
            "code": 0,
            "data": {
                "info": {
                    "uname": "自动识别主播",
                    "face": "https://i0.hdslb.com/avatar.jpg",
                },
            },
        }
        with mock.patch.object(
            recorder_module,
            "_response_json",
            side_effect=[room_response, master_response],
        ):
            room = manager.resolve_room("https://live.bilibili.com/100")

        self.assertEqual(room["platform"], "bilibili")
        self.assertEqual(room["room_id"], "456")
        self.assertEqual(room["name"], "自动识别主播")
        self.assertEqual(room["avatar_url"], "https://i0.hdslb.com/avatar.jpg")
        self.assertEqual(room["url"], "https://live.bilibili.com/456")

    def test_resolves_douyu_streamer_name_and_avatar(self):
        manager = LiveRecorderManager()
        response = {
            "room": {
                "room_id": 9999,
                "room_name": "陪伴每一天",
                "owner_name": "yyfyyf",
                "owner_avatar": "https://apic.douyucdn.cn/avatar.jpg",
            },
        }
        with mock.patch.object(recorder_module, "_response_json", return_value=response):
            room = manager.resolve_room("https://www.douyu.com/9999")

        self.assertEqual(room["platform"], "douyu")
        self.assertEqual(room["room_id"], "9999")
        self.assertEqual(room["name"], "yyfyyf")
        self.assertEqual(room["avatar_url"], "https://apic.douyucdn.cn/avatar.jpg")

    def test_resolves_douyin_streamer_name_avatar_and_room_id(self):
        manager = LiveRecorderManager()
        page = b"""
        <script id="RENDER_DATA" type="application/json">
        %7B%22web_rid%22%3A%22778899%22%2C%22id_str%22%3A%221234567%22%2C
        %22nickname%22%3A%22DouyinHost%22%2C%22title%22%3A%22TonightLive%22%2C
        %22avatar_thumb%22%3A%7B%22url_list%22%3A%5B%22https%3A%2F%2Fexample.com%2Favatar.jpg%22%5D%7D%7D
        </script>
        """
        with mock.patch.object(
            recorder_module,
            "_open_url",
            return_value=(page, "https://live.douyin.com/778899"),
        ), mock.patch.object(recorder_module, "_douyin_cookie_header", return_value=""):
            room = manager.resolve_room("https://live.douyin.com/778899")

        self.assertEqual(room["platform"], "douyin")
        self.assertEqual(room["platform_name"], "抖音")
        self.assertEqual(room["room_id"], "1234567")
        self.assertEqual(room["name"], "DouyinHost")
        self.assertEqual(room["avatar_url"], "https://example.com/avatar.jpg")
        self.assertEqual(room["url"], "https://live.douyin.com/778899")

    def test_resolves_douyin_url_from_full_share_message(self):
        manager = LiveRecorderManager()
        page = b"""
        <script id="RENDER_DATA" type="application/json">
        %7B%22app%22%3A%7B%22user%22%3A%7B%22info%22%3A%7B
        %22secUid%22%3A%22target-sec-user-id%22%2C
        %22nickname%22%3A%22DouyinHost%22%2C
        %22avatarUrl%22%3A%22https%3A%2F%2Fexample.com%2Favatar.jpg%22%2C
        %22roomData%22%3A%7B%22webRid%22%3A%22778899%22%7D
        %7D%7D%7D%7D
        </script>
        """
        share_message = (
            "3- #在抖音，记录美好生活#【天才青争】正在直播，来和我一起支持Ta吧。"
            "复制下方链接，打开【抖音】，直接观看直播！ "
            "https://v.douyin.com/kG8lGVITcRI/ 9@9.com :7pm"
        )
        redirect_url = (
            "https://webcast.amemv.com/douyin/webcast/reflow/1234567"
            "?sec_user_id=viewer-sec-user-id"
            "&extra_params=%7B%22live_common_share_params%22%3A"
            "%22%7B%5C%22sec_relation_user_id%5C%22%3A"
            "%5C%22target-sec-user-id%5C%22%7D%22%7D"
        )
        with mock.patch.object(
            recorder_module,
            "_resolve_redirect_url",
            return_value=redirect_url,
        ), mock.patch.object(
            recorder_module,
            "_response_json",
            return_value={
                "status_code": 0,
                "data": {
                    "room": {
                        "id_str": "1234567",
                        "title": "TonightLive",
                        "owner": {
                            "sec_uid": "target-sec-user-id",
                            "web_rid": "778899",
                            "nickname": "DouyinHost",
                            "avatar_thumb": {
                                "url_list": [
                                    "https://example.com/avatar.jpg",
                                ],
                            },
                        },
                    },
                },
            },
        ), mock.patch.object(
            recorder_module,
            "_open_url",
            return_value=(page, "https://www.douyin.com/user/target-sec-user-id"),
        ) as open_url, mock.patch.object(
            recorder_module,
            "_douyin_cookie_header",
            return_value="",
        ):
            room = manager.resolve_room(share_message)

        open_url.assert_not_called()
        self.assertEqual(room["platform"], "douyin")
        self.assertEqual(room["room_id"], "1234567")
        self.assertEqual(room["sec_uid"], "target-sec-user-id")
        self.assertEqual(room["avatar_url"], "https://example.com/avatar.jpg")
        self.assertEqual(room["url"], "https://live.douyin.com/778899")

    def test_uses_streamer_name_from_douyin_share_message_when_page_omits_it(self):
        manager = LiveRecorderManager()
        page = b"""
        <script id="RENDER_DATA" type="application/json">
        %7B%22web_rid%22%3A%22778899%22%7D
        </script>
        """
        share_message = (
            "#在抖音，记录美好生活#【天才青争】正在直播，来和我一起支持Ta吧。"
            " https://v.douyin.com/kG8lGVITcRI/"
        )
        with mock.patch.object(
            recorder_module,
            "_resolve_redirect_url",
            return_value=(
                "https://webcast.amemv.com/douyin/webcast/reflow/1234567"
                "?sec_user_id=sec-user-id"
            ),
        ), mock.patch.object(
            recorder_module,
            "_response_json",
            side_effect=RecorderConfigError("reflow unavailable"),
        ), mock.patch.object(
            recorder_module,
            "_open_url",
            return_value=(page, "https://www.douyin.com/user/sec-user-id"),
        ), mock.patch.object(
            recorder_module,
            "_douyin_cookie_header",
            return_value="",
        ):
            room = manager.resolve_room(share_message)

        self.assertEqual(room["name"], "天才青争")
        self.assertNotEqual(room["name"], f"抖音主播{room['room_id']}")

    def test_rejects_douyin_room_when_real_streamer_name_is_unavailable(self):
        manager = LiveRecorderManager()
        page = b"""
        <script id="RENDER_DATA" type="application/json">
        %7B%22web_rid%22%3A%22778899%22%7D
        </script>
        """
        with mock.patch.object(
            recorder_module,
            "_open_url",
            return_value=(page, "https://live.douyin.com/778899"),
        ), mock.patch.object(
            recorder_module,
            "_douyin_cookie_header",
            return_value="",
        ):
            with self.assertRaisesRegex(
                RecorderConfigError,
                "没有返回真实主播资料",
            ):
                manager.resolve_room("https://live.douyin.com/778899")

    def test_resolves_numeric_douyu_vanity_room_id(self):
        manager = LiveRecorderManager()
        response = {
            "room": {
                "room_id": 6558897,
                "room_name": "果小果：备战宝可梦",
                "owner_name": "果小果是个弟弟",
                "owner_avatar": "https://apic.douyucdn.cn/fruit.jpg",
            },
        }
        mobile_page = (
            b'<script>window.__DATA__={"roomInfo":{"rid":6558897,'
            b'"vipId":5556,"nickname":"fruit"}}</script>'
        )
        with mock.patch.object(
            recorder_module,
            "_response_json",
            side_effect=[RecorderConfigError("not json"), response],
        ) as response_json, mock.patch.object(
            recorder_module,
            "_open_url",
            return_value=(mobile_page, "https://m.douyu.com/5556"),
        ):
            room = manager.resolve_room("https://www.douyu.com/5556")

        self.assertEqual(room["room_id"], "6558897")
        self.assertEqual(room["name"], "果小果是个弟弟")
        self.assertEqual(room["url"], "https://www.douyu.com/6558897")
        self.assertIn("/betard/5556", response_json.call_args_list[0].args[0])
        self.assertIn("/betard/6558897", response_json.call_args_list[1].args[0])

    def test_config_uploads_each_segment_and_closes_session_after_live(self):
        manager = LiveRecorderManager()
        room = {
            **self.rooms[0],
            "segment_enabled": True,
            "segment_minutes": 60,
            "multipart_enabled": True,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_RUNTIME_DIR", root / "run" / "engine"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([room])

            content = config_path.read_text(encoding="utf-8")
            self.assertIn("file_size: null", content)
            self.assertIn('segment_time: "01:00:00"', content)
            recordings_root = root / "recordings"
            self.assertIn(
                "filename_prefix: " + recorder_module._yaml_string(
                    str(recordings_root / "{streamer}_{title}_%Y-%m-%d_%H-%M")
                ),
                content,
            )
            self.assertIn(
                "filename_prefix: " + recorder_module._yaml_string(str(
                    recordings_root / "开播主播" /
                    "开播主播_{title}_{live_start}" /
                    "开播主播_{title}_%Y-%m-%d_%H-%M"
                )),
                content,
            )
            self.assertNotIn("aaaaaa", content.split("filename_prefix:", 2)[-1].splitlines()[0])
            self.assertNotIn("file_size: 2621440000", content)
            self.assertIn("filtering_threshold: 0", content)
            self.assertIn("segment_processor:", content)
            self.assertIn('- "ingest"', content)
            self.assertIn('- "--session-key"', content)
            self.assertIn("aaaaaa111111", content)
            self.assertIn('- "finalize-session"', content)

    def test_config_enables_douyin_danmaku_and_persisted_cookie(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(recorder_module, "_douyin_cookie_header", return_value="sessionid=secret"), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([self.rooms[0]])

            content = config_path.read_text(encoding="utf-8")
            self.assertIn("douyin_danmaku: true", content)
            self.assertIn('douyin_cookie: "sessionid=secret"', content)

    def test_config_normalizes_bilibili_cookie_for_high_quality_recording(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_dir = root / "config"
            cookie_path = root / "bili_cookies.json"
            config_path = root / "recorder.yaml"
            cookie_path.write_text(
                json.dumps(
                    [
                        {"name": "SESSDATA", "value": "session"},
                        {"name": "bili_jct", "value": "csrf"},
                        {"name": "DedeUserID", "value": "123"},
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "CONFIG_DIR", config_dir), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(recorder_module, "_bilibili_cookie_path", return_value=cookie_path), \
                    mock.patch.object(recorder_module, "_douyin_cookie_header", return_value=""), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([self.rooms[1]])

            normalized_path = config_dir / "recorder.bilibili.cookies.json"
            normalized = json.loads(normalized_path.read_text(encoding="utf-8"))
            content = config_path.read_text(encoding="utf-8")

        self.assertEqual(
            normalized["cookie_info"]["cookies"][0],
            {"name": "SESSDATA", "value": "session"},
        )
        self.assertIn("bili_qn: 25000", content)
        self.assertIn(
            f"bili_cookie_file: {json.dumps(str(normalized_path), ensure_ascii=False)}",
            content,
        )

    def test_config_maps_room_resolution_to_each_platform_quality_override(self):
        manager = LiveRecorderManager()
        rooms = [
            {**self.rooms[1], "recording_quality": "2160p"},
            {**self.rooms[0], "recording_quality": "1080p"},
            {
                "id": "cccccc333333",
                "name": "抖音主播",
                "url": "https://live.douyin.com/300",
                "platform": "douyin",
                "recording_quality": "720p",
            },
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_RUNTIME_DIR", root / "run" / "engine"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(recorder_module, "_douyin_cookie_header", return_value=""), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs(rooms)

            content = config_path.read_text(encoding="utf-8")

        self.assertIn("      bili_qn: 20000", content)
        self.assertIn("      douyu_rate: 4", content)
        self.assertIn('      douyin_quality: "sd"', content)

    def test_config_uploads_segments_as_independent_videos_by_default(self):
        manager = LiveRecorderManager()
        room = {
            **self.rooms[0],
            "segment_enabled": True,
            "segment_minutes": 60,
            "multipart_enabled": False,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([room])

            content = config_path.read_text(encoding="utf-8")
            self.assertIn("segment_processor:", content)
            self.assertIn('- "ingest"', content)
            self.assertNotIn('- "--session-key"', content)
            self.assertNotIn('- "finalize-session"', content)

    def test_config_can_record_a_room_without_segmentation(self):
        manager = LiveRecorderManager()
        room = {
            **self.rooms[0],
            "segment_enabled": False,
            "segment_minutes": 60,
            "multipart_enabled": True,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([room])

            content = config_path.read_text(encoding="utf-8")
            self.assertIn("override:\n      segment_time: null", content)
            self.assertNotIn("ingest --session-key", content)
            self.assertNotIn("finalize-session", content)

    def test_room_recording_defaults_enable_sixty_minute_segments(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            rooms_path = Path(temp_dir) / "rooms.json"
            rooms_path.write_text(json.dumps([self.rooms[0]]), encoding="utf-8")
            with mock.patch.object(recorder_module, "ROOMS_PATH", rooms_path):
                room = manager.list_rooms()[0]

        self.assertTrue(room["segment_enabled"])
        self.assertEqual(room["segment_minutes"], 60)
        self.assertFalse(room["multipart_enabled"])
        self.assertFalse(room["record_only"])
        self.assertFalse(room["danmaku_burn_in"])
        self.assertTrue(room["danmaku_settings_inherit"])
        self.assertEqual(room["recording_quality"], "source")
        self.assertFalse(room["recording_schedule_enabled"])
        self.assertEqual(room["recording_schedule_start"], "00:00")
        self.assertEqual(room["recording_schedule_end"], "23:59")
        self.assertEqual(room["bilibili_collection_id"], "")

    def test_room_recording_settings_are_saved_per_room(self):
        manager = LiveRecorderManager()
        rooms = [dict(item) for item in self.rooms]
        with mock.patch.object(manager, "list_rooms", return_value=rooms), mock.patch.object(
            manager, "_pid", return_value=None
        ), mock.patch.object(manager, "sync_configs") as sync_configs, mock.patch.object(
            manager, "_write_control_state"
        ), mock.patch.object(manager, "_clear_stale_multipart_session") as clear_session, mock.patch.object(
            recorder_module, "_atomic_json"
        ) as atomic_json:
            room, state = manager.save_room_recording_settings(
                "aaaaaa111111",
                segment_enabled=True,
                segment_minutes="90",
                multipart_enabled=True,
                danmaku_burn_in=True,
                recording_quality="1080p",
                recording_schedule_enabled=True,
                recording_schedule_start="22:30",
                recording_schedule_end="06:15",
                bilibili_collection_id="https://space.bilibili.com/1/lists/7320255",
            )

        self.assertEqual(state, "saved")
        self.assertTrue(room["segment_enabled"])
        self.assertEqual(room["segment_minutes"], 90)
        self.assertTrue(room["multipart_enabled"])
        self.assertFalse(room["record_only"])
        self.assertTrue(room["danmaku_burn_in"])
        self.assertEqual(room["recording_quality"], "1080p")
        self.assertTrue(room["recording_schedule_enabled"])
        self.assertEqual(room["recording_schedule_start"], "22:30")
        self.assertEqual(room["recording_schedule_end"], "06:15")
        self.assertEqual(room["bilibili_collection_id"], "7320255")
        persisted_rooms = atomic_json.call_args_list[0].args[1]
        self.assertNotIn("segment_minutes", persisted_rooms[1])
        sync_configs.assert_called_once_with(persisted_rooms)
        clear_session.assert_not_called()

    def test_room_can_override_global_danmaku_settings_as_a_group(self):
        manager = LiveRecorderManager()
        rooms = [dict(item) for item in self.rooms]
        with mock.patch.object(manager, "list_rooms", return_value=rooms), mock.patch.object(
            manager, "_pid", return_value=None
        ), mock.patch.object(manager, "sync_configs"), mock.patch.object(
            manager, "_write_control_state"
        ), mock.patch.object(recorder_module, "_atomic_json"):
            room, _state = manager.save_room_recording_settings(
                "aaaaaa111111", segment_enabled=True, segment_minutes=60,
                multipart_enabled=False, danmaku_settings_inherit=False,
                danmaku_duration_seconds=10, danmaku_font_size=42,
                danmaku_opacity=0.92, danmaku_encoder="nvidia",
                danmaku_encode_preset="p5", danmaku_encode_quality=20,
            )

        self.assertFalse(room["danmaku_settings_inherit"])
        self.assertEqual(room["danmaku_duration_seconds"], 10)
        self.assertEqual(room["danmaku_encoder"], "nvidia")
        self.assertEqual(room["danmaku_encode_preset"], "p5")
        self.assertEqual(room["danmaku_encode_crf"], 20)

    def test_recording_schedule_rejects_equal_or_invalid_times(self):
        manager = LiveRecorderManager()
        rooms = [dict(item) for item in self.rooms]
        with mock.patch.object(manager, "list_rooms", return_value=rooms):
            with self.assertRaisesRegex(RecorderConfigError, "不能相同"):
                manager.save_room_recording_settings(
                    "aaaaaa111111",
                    segment_enabled=True,
                    segment_minutes=60,
                    multipart_enabled=False,
                    recording_schedule_enabled=True,
                    recording_schedule_start="08:00",
                    recording_schedule_end="08:00",
                )
            with self.assertRaisesRegex(RecorderConfigError, "HH:MM"):
                manager.save_room_recording_settings(
                    "aaaaaa111111",
                    segment_enabled=True,
                    segment_minutes=60,
                    multipart_enabled=False,
                    recording_schedule_enabled=True,
                    recording_schedule_start="tomorrow",
                    recording_schedule_end="08:00",
                )

    def test_recording_setting_change_safely_rotates_an_active_segment(self):
        manager = LiveRecorderManager()
        rooms = [{
            **self.rooms[0],
            "segment_enabled": True,
            "segment_minutes": 60,
            "multipart_enabled": True,
        }]
        runtime_rooms = [{
            **rooms[0],
            "runtime": {"recording": True},
        }]
        with mock.patch.object(manager, "list_rooms", return_value=rooms), mock.patch.object(
            manager, "_pid", return_value=123
        ), mock.patch.object(
            manager, "rooms_with_status", return_value=runtime_rooms
        ), mock.patch.object(manager, "sync_configs"), mock.patch.object(
            manager, "_write_control_state"
        ), mock.patch.object(manager, "_clear_stale_multipart_session") as clear_session, mock.patch.object(
            manager, "_ensure_reload_thread"
        ) as ensure_reload, mock.patch.object(recorder_module, "_atomic_json") as atomic_json:
            room, state = manager.save_room_recording_settings(
                "aaaaaa111111",
                segment_enabled=True,
                segment_minutes="30",
                multipart_enabled=False,
            )

        self.assertEqual(state, "pending")
        self.assertFalse(room["multipart_enabled"])
        self.assertTrue(atomic_json.call_args_list[-1].args[1]["force_segment_boundary"])
        clear_session.assert_not_called()
        ensure_reload.assert_called_once()

    def test_record_only_room_keeps_files_without_upload_hooks(self):
        manager = LiveRecorderManager()
        room = {
            **self.rooms[0],
            "segment_enabled": True,
            "segment_minutes": 60,
            "multipart_enabled": True,
            "record_only": True,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "recorder.yaml"
            with mock.patch.object(recorder_module, "CONFIG_DIR", root / "config"), \
                    mock.patch.object(recorder_module, "RECORDINGS_DIR", root / "recordings"), \
                    mock.patch.object(recorder_module, "LOG_PATH", root / "logs" / "recorder.log"), \
                    mock.patch.object(recorder_module, "PID_PATH", root / "run" / "recorder.pid"), \
                    mock.patch.object(recorder_module, "RECORDER_CONFIG_PATH", config_path), \
                    mock.patch.object(manager, "_sync_bridge_profiles"):
                manager.sync_configs([room])

            content = config_path.read_text(encoding="utf-8")
            self.assertIn('- "record-only"', content)
            self.assertIn('- "--room-id"', content)
            self.assertNotIn('- "ingest"', content)
            self.assertNotIn('- "finalize-session"', content)
            self.assertFalse(manager.room_multipart_enabled(room))

    def test_readding_legacy_room_updates_profile_without_duplicate(self):
        manager = LiveRecorderManager()
        legacy_room = {
            "id": "legacy-room",
            "name": "旧名称",
            "url": "https://www.douyu.com/9999",
            "platform": "douyu",
            "segment_enabled": False,
            "segment_minutes": 90,
            "multipart_enabled": False,
            "record_only": True,
        }
        resolved = {
            "platform": "douyu",
            "platform_name": "斗鱼",
            "room_id": "9999",
            "name": "新名称",
            "avatar_url": "https://apic.douyucdn.cn/new.jpg",
            "url": "https://www.douyu.com/9999",
            "live_title": "直播标题",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            rooms_path = Path(temp_dir) / "rooms.json"
            rooms_path.write_text(json.dumps([legacy_room]), encoding="utf-8")
            with mock.patch.object(recorder_module, "ROOMS_PATH", rooms_path), mock.patch.object(
                manager, "resolve_room", return_value=resolved
            ), mock.patch.object(manager, "sync_configs"), mock.patch.object(
                manager, "_write_control_state"
            ):
                room = manager.add_room_from_url(resolved["url"])
            saved = json.loads(rooms_path.read_text(encoding="utf-8"))

        self.assertEqual(len(saved), 1)
        self.assertEqual(room["id"], "legacy-room")
        self.assertEqual(room["name"], "新名称")
        self.assertEqual(room["platform_room_id"], "9999")
        self.assertEqual(room["avatar_url"], "https://apic.douyucdn.cn/new.jpg")
        self.assertFalse(room["segment_enabled"])
        self.assertEqual(room["segment_minutes"], 90)
        self.assertTrue(room["record_only"])

    def test_add_room_applies_recording_settings_at_creation(self):
        manager = LiveRecorderManager()
        resolved = {
            "platform": "douyu",
            "platform_name": "斗鱼",
            "room_id": "9999",
            "name": "yyfyyf",
            "avatar_url": "https://example.com/avatar.jpg",
            "url": "https://www.douyu.com/9999",
            "live_title": "陪伴每一天",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            rooms_path = Path(temp_dir) / "rooms.json"
            with mock.patch.object(recorder_module, "ROOMS_PATH", rooms_path), mock.patch.object(
                manager, "resolve_room", return_value=resolved
            ), mock.patch.object(manager, "sync_configs"), mock.patch.object(
                manager, "_write_control_state"
            ):
                room = manager.add_room_from_url(
                    resolved["url"],
                    segment_enabled=True,
                    segment_minutes=45,
                    multipart_enabled=True,
                    record_only=True,
                    danmaku_burn_in=True,
                    recording_quality="720p",
                )

        self.assertTrue(room["segment_enabled"])
        self.assertEqual(room["segment_minutes"], 45)
        self.assertTrue(room["record_only"])
        self.assertFalse(room["multipart_enabled"])
        self.assertTrue(room["danmaku_burn_in"])
        self.assertEqual(room["recording_quality"], "720p")

    def test_search_rooms_returns_douyu_candidates(self):
        manager = LiveRecorderManager()
        payload = {
            "data": {
                "list": [{
                    "roomId": 9999,
                    "nickname": "yyfyyf",
                    "avatar": "//example.com/avatar.jpg",
                    "roomName": "陪伴每一天",
                    "cateName": "DOTA2",
                    "isLive": 1,
                }]
            }
        }
        with mock.patch.object(
            recorder_module,
            "_post_form_json",
            return_value=payload,
        ), mock.patch.object(
            manager,
            "_search_bilibili_rooms",
            return_value=[],
        ):
            result = manager.search_rooms_with_diagnostics("YYF")

        rooms = result["rooms"]
        self.assertEqual(len(rooms), 1)
        self.assertEqual(rooms[0]["url"], "https://www.douyu.com/9999")
        self.assertEqual(rooms[0]["name"], "yyfyyf")
        self.assertEqual(rooms[0]["avatar_url"], "https://example.com/avatar.jpg")
        self.assertTrue(rooms[0]["is_live"])
        self.assertEqual(result["platforms"][1]["count"], 1)

    def test_maps_biliup_worker_status_per_room(self):
        payload = {
            "rooms": [
                {
                    "downloader_status": "Ok(Working)",
                    "live_streamer": {
                        "remark": "开播主播_aaaaaa",
                        "url": "https://www.douyu.com/100",
                    },
                },
                {
                    "downloader_status": "Ok(Idle)",
                    "live_streamer": {
                        "remark": "离线主播_bbbbbb",
                        "url": "https://live.bilibili.com/200",
                    },
                },
            ]
        }
        infos = [
            {
                "url": "https://www.douyu.com/100",
                "title": "真实直播标题",
                "date": int(time.time()) - 65,
            }
        ]

        rooms = LiveRecorderManager._merge_room_runtime(self.rooms, True, payload, infos)

        self.assertEqual(rooms[0]["runtime"]["state"], "recording")
        self.assertEqual(rooms[0]["runtime"]["label"], "录制中")
        self.assertGreaterEqual(rooms[0]["runtime"]["duration_seconds"], 65)
        self.assertEqual(rooms[0]["runtime"]["live_title"], "真实直播标题")
        self.assertEqual(rooms[1]["runtime"]["state"], "offline")
        self.assertEqual(rooms[1]["runtime"]["label"], "未开播")
        self.assertEqual(rooms[0]["runtime"]["segment_time"], "01:00:00")

    def test_attaches_current_video_file_to_recording_room(self):
        manager = LiveRecorderManager()
        rooms = LiveRecorderManager._merge_room_runtime(
            self.rooms[:1],
            True,
            {
                "rooms": [{
                    "downloader_status": "Ok(Working)",
                    "live_streamer": {
                        "remark": "开播主播_aaaaaa",
                        "url": "https://www.douyu.com/100",
                    },
                }]
            },
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            recording_path = Path(temp_dir) / "开播主播_aaaaaa_2026-07-24.flv"
            recording_path.write_bytes(b"video")
            with mock.patch.object(recorder_module, "RECORDINGS_DIR", Path(temp_dir)):
                enriched = manager._attach_current_recording_files(rooms)

        self.assertEqual(enriched[0]["runtime"]["current_file"], recording_path.name)
        self.assertEqual(enriched[0]["runtime"]["current_file_size_bytes"], 5)

    def test_prefers_current_ffmpeg_part_over_previous_finalized_segment(self):
        manager = LiveRecorderManager()
        rooms = LiveRecorderManager._merge_room_runtime(
            self.rooms[:1],
            True,
            {
                "rooms": [{
                    "downloader_status": "Ok(Working)",
                    "live_streamer": {
                        "remark": "开播主播_aaaaaa",
                        "url": "https://www.douyu.com/100",
                    },
                }]
            },
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            previous = root / "开播主播_aaaaaa_2026-07-24_13-00.flv"
            current = root / "开播主播_aaaaaa_2026-07-24_14-00.flv.part"
            previous.write_bytes(b"previous")
            current.write_bytes(b"current")
            os.utime(previous, (time.time() - 60, time.time() - 60))
            with mock.patch.object(recorder_module, "RECORDINGS_DIR", root):
                enriched = manager._attach_current_recording_files(rooms)

        self.assertEqual(enriched[0]["runtime"]["current_file"], current.name)
        self.assertEqual(enriched[0]["runtime"]["current_file_size_bytes"], 7)

    def test_engine_stopped_does_not_claim_room_is_monitored(self):
        rooms = LiveRecorderManager._merge_room_runtime(self.rooms, False)

        self.assertTrue(all(room["runtime"]["state"] == "stopped" for room in rooms))
        self.assertTrue(all(room["runtime"]["label"] == "引擎未启动" for room in rooms))

    def test_manually_stopped_room_overrides_stale_worker_status(self):
        rooms = [dict(self.rooms[0], enabled=False)]
        payload = {
            "rooms": [
                {
                    "downloader_status": "Working",
                    "live_streamer": {"url": rooms[0]["url"], "remark": "开播主播_aaaaaa"},
                }
            ]
        }

        merged = LiveRecorderManager._merge_room_runtime(rooms, True, payload)

        self.assertEqual(merged[0]["runtime"]["state"], "paused")
        self.assertEqual(merged[0]["runtime"]["label"], "已手动停止")
        self.assertFalse(merged[0]["runtime"]["manual_enabled"])

    def test_daily_recording_schedule_supports_daytime_and_cross_midnight(self):
        daytime = {
            **self.rooms[0],
            "recording_schedule_enabled": True,
            "recording_schedule_start": "09:30",
            "recording_schedule_end": "18:00",
        }
        overnight = {
            **self.rooms[0],
            "recording_schedule_enabled": True,
            "recording_schedule_start": "22:00",
            "recording_schedule_end": "06:30",
        }

        self.assertTrue(LiveRecorderManager._recording_schedule_allows(
            daytime, datetime(2026, 8, 1, 9, 30)
        ))
        self.assertFalse(LiveRecorderManager._recording_schedule_allows(
            daytime, datetime(2026, 8, 1, 18, 0)
        ))
        self.assertTrue(LiveRecorderManager._recording_schedule_allows(
            overnight, datetime(2026, 8, 1, 23, 15)
        ))
        self.assertTrue(LiveRecorderManager._recording_schedule_allows(
            overnight, datetime(2026, 8, 2, 5, 0)
        ))
        self.assertFalse(LiveRecorderManager._recording_schedule_allows(
            overnight, datetime(2026, 8, 1, 12, 0)
        ))

    def test_scheduled_pause_overrides_stale_worker_status(self):
        room = {
            **self.rooms[0],
            "enabled": True,
            "recording_schedule_enabled": True,
            "recording_schedule_start": "09:00",
            "recording_schedule_end": "10:00",
        }
        payload = {"rooms": [{
            "downloader_status": "Working",
            "live_streamer": {"url": room["url"], "remark": "开播主播_aaaaaa"},
        }]}

        merged = LiveRecorderManager._merge_room_runtime(
            [room], True, payload, now=datetime(2026, 8, 1, 12, 0)
        )

        runtime = merged[0]["runtime"]
        self.assertEqual(runtime["state"], "paused")
        self.assertEqual(runtime["label"], "定时暂停")
        self.assertTrue(runtime["manual_enabled"])
        self.assertFalse(runtime["effective_enabled"])

    def test_control_state_combines_manual_and_scheduled_switches(self):
        manager = LiveRecorderManager()
        rooms = [
            {**self.rooms[0], "enabled": False},
            {
                **self.rooms[1],
                "enabled": True,
                "recording_schedule_enabled": True,
                "recording_schedule_start": "09:00",
                "recording_schedule_end": "10:00",
            },
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            control_path = Path(temp_dir) / "control.json"
            with mock.patch.object(recorder_module, "CONTROL_PATH", control_path), mock.patch.object(
                manager, "_room_recording_enabled", side_effect=[False, False]
            ):
                manager._write_control_state(rooms)
            controls = json.loads(control_path.read_text(encoding="utf-8"))

        self.assertFalse(controls["rooms"][self.rooms[0]["url"]])
        self.assertFalse(controls["rooms"][self.rooms[1]["url"]])

    def test_disk_pressure_pauses_then_restores_only_enabled_rooms(self):
        manager = LiveRecorderManager()
        rooms = [self.rooms[0], {**self.rooms[1], "enabled": False}]
        active, disabled = (room["url"] for room in rooms)
        gib = 1024 ** 3
        usage = {"recordings_free_bytes": 10 * gib,
                 "recordings_total_bytes": 200 * gib,
                 "recordings_free_text": "10 GB"}
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            recorder_module, "CONTROL_PATH", Path(temp) / "control.json"
        ) as control, mock.patch.object(
            recorder_module, "recordings_disk_usage", return_value=usage,
        ):
            manager._write_control_state(rooms)
            self.assertEqual(json.loads(control.read_text())["rooms"], {
                active: False, disabled: False,
            })
            worker = {"rooms": [{
                "live_streamer": {"url": active}, "downloader_status": "Working",
            }]}
            runtime = manager._merge_room_runtime(
                rooms, True, worker, storage_paused=True,
            )[0]["runtime"]
            self.assertEqual(runtime["label"], "磁盘空间不足")
            self.assertTrue(runtime["recording"])

            manager = LiveRecorderManager()
            # A failed check or a small fluctuation must not restart recording.
            for free in (None, 11 * gib):
                usage["recordings_free_bytes"] = free
                manager._write_control_state(rooms)
                self.assertFalse(json.loads(control.read_text())["rooms"][active])

            usage["recordings_free_bytes"] = 15 * gib
            manager._write_control_state(rooms)
            self.assertEqual(json.loads(control.read_text())["rooms"], {
                active: True, disabled: False,
            })
            self.assertNotIn("enabled", rooms[0])
            self.assertFalse(rooms[1]["enabled"])

    def test_stopping_one_room_persists_control_without_stopping_engine(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            rooms_path = Path(temp_dir) / "rooms.json"
            control_path = Path(temp_dir) / "control.json"
            rooms_path.write_text(json.dumps(self.rooms), encoding="utf-8")
            with mock.patch.object(recorder_module, "ROOMS_PATH", rooms_path), mock.patch.object(
                recorder_module, "CONTROL_PATH", control_path
            ), mock.patch.object(manager, "_pid", return_value=4321):
                room = manager.set_room_recording("aaaaaa111111", False)

            saved_rooms = json.loads(rooms_path.read_text(encoding="utf-8"))
            controls = json.loads(control_path.read_text(encoding="utf-8"))

        self.assertFalse(room["enabled"])
        self.assertFalse(saved_rooms[0]["enabled"])
        self.assertFalse(controls["rooms"]["https://www.douyu.com/100"])
        self.assertTrue(controls["rooms"]["https://live.bilibili.com/200"])

    def test_restarting_room_clears_stale_failed_multipart_session(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            rooms_path = root / "rooms.json"
            control_path = root / "control.json"
            state_path = root / "state.sqlite3"
            rooms = [dict(self.rooms[0], enabled=False)]
            rooms_path.write_text(json.dumps(rooms), encoding="utf-8")
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute(
                    """CREATE TABLE multipart_sessions (
                       session_key TEXT PRIMARY KEY, status TEXT NOT NULL,
                       result_json TEXT NOT NULL, created_at TEXT NOT NULL,
                       updated_at TEXT NOT NULL)"""
                )
                db.execute(
                    "INSERT INTO multipart_sessions VALUES (?, 'open', '{}', 'old', 'old')",
                    ("aaaaaa111111",),
                )

            with mock.patch.object(recorder_module, "ROOMS_PATH", rooms_path), mock.patch.object(
                recorder_module, "CONTROL_PATH", control_path
            ), mock.patch.object(manager, "_pipeline_state_path", return_value=state_path), mock.patch.object(
                manager, "_pid", return_value=4321
            ):
                room = manager.set_room_recording("aaaaaa111111", True)

            with closing(sqlite3.connect(state_path)) as db, db:
                session = db.execute(
                    "SELECT status FROM multipart_sessions WHERE session_key=?",
                    ("aaaaaa111111",),
                ).fetchone()

        self.assertTrue(room["enabled"])
        self.assertIsNone(session)

    def test_pipeline_state_path_matches_bridge_config_symlink_target(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            app_root = root / "app"
            data_root = root / "data"
            app_root.mkdir()
            data_root.mkdir()
            real_config = data_root / "bridge.config.json"
            real_config.write_text(
                json.dumps({"state_db": ".bridge/state.sqlite3"}),
                encoding="utf-8",
            )
            config_link = app_root / "bridge.config.json"
            self._symlink_or_skip(config_link, real_config)

            with mock.patch.object(recorder_module, "BRIDGE_CONFIG_PATH", config_link):
                state_path = manager._pipeline_state_path()

        self.assertEqual(state_path, (data_root / ".bridge" / "state.sqlite3").resolve())

    def test_stale_pid_reused_by_web_process_is_not_treated_as_worker(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pid_path = root / "recorder.pid"
            status_path = root / "status.json"
            pid_path.write_text(str(os.getpid()), encoding="utf-8")
            status_path.write_text(
                json.dumps({"pid": os.getpid(), "updated_at": time.time() - 90}),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "PID_PATH", pid_path), mock.patch.object(
                recorder_module, "STATUS_PATH", status_path
            ):
                pid = manager._pid()

            self.assertIsNone(pid)
            self.assertFalse(pid_path.exists())

    def test_recorder_start_failure_closes_log_and_clears_process_state(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            binary = root / "biliup"
            binary.write_bytes(b"binary")
            log_path = root / "logs" / "recorder.log"
            log_path.parent.mkdir()
            pid_path = root / "recorder.pid"
            status_path = root / "status.json"
            with mock.patch.object(
                manager, "_pid", return_value=None
            ), mock.patch.object(
                manager, "list_rooms", return_value=[{"id": "room-1"}]
            ), mock.patch.object(
                type(manager),
                "binary_path",
                new_callable=mock.PropertyMock,
                return_value=binary,
            ), mock.patch.object(
                manager, "sync_configs"
            ), mock.patch.object(
                manager, "_write_control_state"
            ), mock.patch.object(
                recorder_module, "LOG_PATH", log_path
            ), mock.patch.object(
                recorder_module, "PID_PATH", pid_path
            ), mock.patch.object(
                recorder_module, "STATUS_PATH", status_path
            ), mock.patch.object(
                recorder_module, "RECORDER_RUNTIME_DIR", root
            ), mock.patch.object(
                recorder_module.subprocess,
                "Popen",
                side_effect=OSError("spawn failed"),
            ):
                with self.assertRaisesRegex(RecorderConfigError, "spawn failed"):
                    manager.start()

            self.assertIsNone(manager._process)
            self.assertIsNone(manager._log_handle)
            self.assertFalse(pid_path.exists())

    def test_recorder_pid_write_failure_terminates_untracked_worker(self):
        manager = LiveRecorderManager()
        process = mock.Mock(pid=43210)
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            binary = root / "biliup"
            binary.write_bytes(b"binary")
            log_path = root / "recorder.log"
            with mock.patch.object(
                manager, "_pid", return_value=None
            ), mock.patch.object(
                manager, "list_rooms", return_value=[{"id": "room-1"}]
            ), mock.patch.object(
                type(manager),
                "binary_path",
                new_callable=mock.PropertyMock,
                return_value=binary,
            ), mock.patch.object(
                manager, "sync_configs"
            ), mock.patch.object(
                manager, "_write_control_state"
            ), mock.patch.object(
                recorder_module, "LOG_PATH", log_path
            ), mock.patch.object(
                recorder_module, "PID_PATH", root / "recorder.pid"
            ), mock.patch.object(
                recorder_module, "STATUS_PATH", root / "status.json"
            ), mock.patch.object(
                recorder_module, "RECORDER_RUNTIME_DIR", root
            ), mock.patch.object(
                recorder_module.subprocess, "Popen", return_value=process
            ), mock.patch.object(
                recorder_module,
                "atomic_write_text",
                side_effect=OSError("disk full"),
            ), mock.patch.object(
                recorder_module.os, "killpg", create=True
            ) as killpg:
                with self.assertRaisesRegex(RecorderConfigError, "disk full"):
                    manager.start()

            if os.name == "nt":
                process.terminate.assert_called_once_with()
                killpg.assert_not_called()
            else:
                killpg.assert_called_once_with(43210, recorder_module.signal.SIGTERM)
            process.wait.assert_called_once_with(timeout=3)
            self.assertIsNone(manager._process)
            self.assertIsNone(manager._log_handle)

    @unittest.skipIf(os.name == "nt", "POSIX signal behavior")
    def test_recorder_stop_permission_failure_preserves_pid_tracking(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pid_path = root / "recorder.pid"
            status_path = root / "status.json"
            pid_path.write_text("43210", encoding="utf-8")
            status_path.write_text("{}", encoding="utf-8")
            with mock.patch.object(
                manager, "_pid", return_value=43210
            ), mock.patch.object(
                recorder_module, "PID_PATH", pid_path
            ), mock.patch.object(
                recorder_module, "STATUS_PATH", status_path
            ), mock.patch.object(
                recorder_module.os,
                "killpg",
                side_effect=PermissionError("denied"),
            ), mock.patch.object(
                recorder_module.os,
                "kill",
                side_effect=PermissionError("denied"),
            ):
                with self.assertRaisesRegex(RecorderConfigError, "没有权限停止"):
                    manager.stop()

            self.assertTrue(pid_path.exists())
            self.assertTrue(status_path.exists())

    def test_auxiliary_thread_start_failures_remain_retryable(self):
        manager = LiveRecorderManager()
        with mock.patch.object(
            recorder_module.threading, "Thread"
        ) as thread_class:
            thread_class.return_value.start.side_effect = RuntimeError(
                "cannot start thread"
            )
            manager._ensure_recording_notification_thread()
            manager._ensure_reload_thread()
            manager._ensure_recording_schedule_thread()
            manager._ensure_orphan_recovery_thread()
            manager._ensure_upload_retry_thread()

        self.assertIsNone(manager._recording_notification_thread)
        self.assertIsNone(manager._reload_thread)
        self.assertIsNone(manager._recording_schedule_thread)
        self.assertIsNone(manager._orphan_recovery_thread)
        self.assertIsNone(manager._upload_retry_thread)
        self.assertEqual(thread_class.return_value.start.call_count, 5)

    def test_container_restart_marks_interrupted_cover_as_retryable_failure(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, status TEXT, error TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, error TEXT,
                        finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES ('job-1', 'processing', NULL, 'old')"
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES ('job-1', 'cover', 'running', NULL, NULL, 'old')"
                )

            with mock.patch.object(manager, "_pipeline_state_path", return_value=state_path):
                recovered = manager.recover_interrupted_pipeline_jobs()

            with closing(sqlite3.connect(state_path)) as db, db:
                upload = db.execute(
                    "SELECT status, error FROM uploads WHERE fingerprint='job-1'"
                ).fetchone()
                stage = db.execute(
                    "SELECT status, error, finished_at FROM upload_stages WHERE fingerprint='job-1'"
                ).fetchone()

        self.assertEqual(recovered, 1)
        self.assertEqual(upload[0], "failed")
        self.assertIn("点击重试", upload[1])
        self.assertEqual(stage[0], "failed")
        self.assertIn("点击重试", stage[1])
        self.assertIsNotNone(stage[2])

    def test_container_restart_repairs_failed_stage_with_processing_parent(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, status TEXT, error TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, error TEXT,
                        finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES ('job-1', 'processing', NULL, 'old')"
                )
                db.execute(
                    """INSERT INTO upload_stages
                       VALUES ('job-1', 'upload', 'failed', '上传中断', 'old', 'old')"""
                )

            with mock.patch.object(manager, "_pipeline_state_path", return_value=state_path):
                recovered = manager.recover_interrupted_pipeline_jobs()

            with closing(sqlite3.connect(state_path)) as db, db:
                upload = db.execute(
                    "SELECT status, error FROM uploads WHERE fingerprint='job-1'"
                ).fetchone()

        self.assertEqual(recovered, 1)
        self.assertEqual(upload[0], "failed")
        self.assertIn("点击重试", upload[1])

    def test_stalled_running_upload_is_terminated_failed_and_not_auto_retried(self):
        manager = LiveRecorderManager()
        fingerprint = "a" * 64
        old = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(
            timespec="seconds"
        )
        details = {
            "worker_pid": 4321,
            "upload_progress": {
                "uploaded_bytes": 64 * 1024 * 1024,
                "total_bytes": 6 * 1024 * 1024 * 1024,
            },
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT,
                        platform TEXT, status TEXT, result_json TEXT,
                        error TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT,
                        details_json TEXT, error TEXT, finished_at TEXT,
                        updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', '{}', NULL, ?)",
                    (fingerprint, "recording.flv", old),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'running', ?, NULL, NULL, ?)",
                    (fingerprint, json.dumps(details), old),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager, "_pipeline_worker_pid", return_value=4321
            ), mock.patch.object(
                manager, "_terminate_pipeline_worker", return_value=4321
            ) as terminate:
                failed = manager.fail_stalled_upload_jobs()

            with closing(sqlite3.connect(state_path)) as db:
                upload = db.execute(
                    "SELECT status, error FROM uploads WHERE fingerprint=?",
                    (fingerprint,),
                ).fetchone()
                stage = db.execute(
                    "SELECT status, details_json, error FROM upload_stages WHERE fingerprint=?",
                    (fingerprint,),
                ).fetchone()

        self.assertEqual(failed, 1)
        terminate.assert_called_once()
        self.assertEqual(upload[0], "failed")
        self.assertIn("连续 10 分钟没有进度", upload[1])
        self.assertEqual(stage[0], "failed")
        self.assertIn("后续任务已放行", stage[2])
        stalled_details = json.loads(stage[1])
        self.assertTrue(stalled_details["auto_retry_disabled"])
        self.assertEqual(stalled_details["stall_timeout_seconds"], 600)

    def test_recent_running_upload_is_not_failed(self):
        manager = LiveRecorderManager()
        fingerprint = "b" * 64
        recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(
            timespec="seconds"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT,
                        platform TEXT, status TEXT, result_json TEXT,
                        error TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT,
                        details_json TEXT, error TEXT, finished_at TEXT,
                        updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', '{}', NULL, ?)",
                    (fingerprint, "recording.flv", recent),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'running', '{}', NULL, NULL, ?)",
                    (fingerprint, recent),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "_terminate_pipeline_worker") as terminate:
                failed = manager.fail_stalled_upload_jobs()

            with closing(sqlite3.connect(state_path)) as db:
                status = db.execute(
                    "SELECT status FROM uploads WHERE fingerprint=?",
                    (fingerprint,),
                ).fetchone()[0]

        self.assertEqual(failed, 0)
        terminate.assert_not_called()
        self.assertEqual(status, "processing")

    def test_paused_started_upload_expires_but_review_pause_is_preserved(self):
        manager = LiveRecorderManager()
        upload_fingerprint = "c" * 64
        review_fingerprint = "d" * 64
        old = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(
            timespec="seconds"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT,
                        platform TEXT, status TEXT, result_json TEXT,
                        error TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT,
                        details_json TEXT, error TEXT, finished_at TEXT,
                        updated_at TEXT
                    );
                    """
                )
                for fingerprint in (upload_fingerprint, review_fingerprint):
                    db.execute(
                        "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'paused', '{}', NULL, ?)",
                        (fingerprint, "recording.flv", old),
                    )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'paused', ?, NULL, NULL, ?)",
                    (
                        upload_fingerprint,
                        json.dumps({"upload_progress": {"uploaded_bytes": 1}}),
                        old,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'paused', '{}', NULL, NULL, ?)",
                    (review_fingerprint, old),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "_terminate_pipeline_worker") as terminate:
                failed = manager.fail_stalled_upload_jobs()

            with closing(sqlite3.connect(state_path)) as db:
                statuses = dict(
                    db.execute("SELECT fingerprint, status FROM uploads").fetchall()
                )

        self.assertEqual(failed, 1)
        terminate.assert_not_called()
        self.assertEqual(statuses[upload_fingerprint], "failed")
        self.assertEqual(statuses[review_fingerprint], "paused")

    def test_add_room_reloads_running_idle_worker(self):
        manager = LiveRecorderManager()
        new_room = {"id": "cccccc333333", "name": "新主播"}
        with mock.patch.object(manager, "_pid", return_value=4321), mock.patch.object(
            manager, "save_room", return_value=new_room
        ), mock.patch.object(
            manager,
            "rooms_with_status",
            return_value=[{"runtime": {"recording": False}}],
        ), mock.patch.object(manager, "stop") as stop, mock.patch.object(manager, "start") as start:
            room, state = manager.save_room_and_reload("新主播", "https://www.douyu.com/300")

        self.assertEqual(room, new_room)
        self.assertEqual(state, "reloaded")
        stop.assert_called_once_with()
        start.assert_called_once_with()

    def test_add_room_defers_reload_while_another_room_is_recording(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            reload_path = Path(temp_dir) / "reload.json"
            with mock.patch.object(recorder_module, "RELOAD_PATH", reload_path), mock.patch.object(
                manager, "_pid", return_value=4321
            ), mock.patch.object(
                manager, "save_room", return_value={"id": "cccccc333333"}
            ), mock.patch.object(
                manager,
                "rooms_with_status",
                return_value=[{"runtime": {"recording": True}}],
            ), mock.patch.object(manager, "_ensure_reload_thread") as ensure_thread:
                _, state = manager.save_room_and_reload("新主播", "https://www.douyu.com/300")
                marker_exists = reload_path.exists()

        self.assertEqual(state, "pending")
        self.assertTrue(marker_exists)
        ensure_thread.assert_called_once_with()

    def test_delete_room_reloads_running_idle_worker(self):
        manager = LiveRecorderManager()
        with mock.patch.object(manager, "_pid", return_value=4321), mock.patch.object(
            manager, "list_rooms", side_effect=[self.rooms, [self.rooms[1]]]
        ), mock.patch.object(
            manager,
            "rooms_with_status",
            return_value=[
                dict(self.rooms[0], runtime={"recording": False}),
                dict(self.rooms[1], runtime={"recording": False}),
            ],
        ), mock.patch.object(manager, "delete_room", return_value=True) as delete, mock.patch.object(
            manager, "stop"
        ) as stop, mock.patch.object(manager, "start") as start:
            state = manager.delete_room_and_reload("aaaaaa111111")

        self.assertEqual(state, "reloaded")
        delete.assert_called_once_with("aaaaaa111111")
        stop.assert_called_once_with()
        start.assert_called_once_with()

    def test_delete_recording_room_requires_safe_stop_first(self):
        manager = LiveRecorderManager()
        with mock.patch.object(manager, "_pid", return_value=4321), mock.patch.object(
            manager, "list_rooms", return_value=self.rooms
        ), mock.patch.object(
            manager,
            "rooms_with_status",
            return_value=[
                dict(self.rooms[0], runtime={"recording": True}),
                dict(self.rooms[1], runtime={"recording": False}),
            ],
        ), mock.patch.object(manager, "delete_room") as delete:
            with self.assertRaises(RecorderConfigError):
                manager.delete_room_and_reload("aaaaaa111111")

        delete.assert_not_called()

    def test_delete_room_defers_reload_while_other_room_records(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            reload_path = Path(temp_dir) / "reload.json"
            with mock.patch.object(recorder_module, "RELOAD_PATH", reload_path), mock.patch.object(
                manager, "_pid", return_value=4321
            ), mock.patch.object(
                manager, "list_rooms", side_effect=[self.rooms, [self.rooms[1]]]
            ), mock.patch.object(
                manager,
                "rooms_with_status",
                return_value=[
                    dict(self.rooms[0], runtime={"recording": False}),
                    dict(self.rooms[1], runtime={"recording": True}),
                ],
            ), mock.patch.object(manager, "delete_room", return_value=True), mock.patch.object(
                manager, "_ensure_reload_thread"
            ) as ensure_thread:
                state = manager.delete_room_and_reload("aaaaaa111111")

            self.assertTrue(reload_path.exists())

        self.assertEqual(state, "pending")
        ensure_thread.assert_called_once_with()

    def test_delete_room_turns_config_write_error_into_visible_warning(self):
        manager = LiveRecorderManager()
        with mock.patch.object(
            manager, "list_rooms", return_value=self.rooms
        ), mock.patch.object(
            recorder_module, "_atomic_json", side_effect=PermissionError("file in use")
        ):
            with self.assertRaisesRegex(RecorderConfigError, "无法更新直播间配置"):
                manager.delete_room("aaaaaa111111")

    def test_delete_room_turns_windows_reload_error_into_visible_warning(self):
        manager = LiveRecorderManager()
        with mock.patch.object(manager, "_pid", return_value=4321), mock.patch.object(
            manager, "list_rooms", side_effect=[self.rooms, [self.rooms[1]]]
        ), mock.patch.object(
            manager,
            "rooms_with_status",
            return_value=[
                dict(self.rooms[0], runtime={"recording": False}),
                dict(self.rooms[1], runtime={"recording": False}),
            ],
        ), mock.patch.object(manager, "delete_room", return_value=True), mock.patch.object(
            manager, "stop", side_effect=PermissionError("file in use")
        ):
            with self.assertRaisesRegex(RecorderConfigError, "直播间已删除"):
                manager.delete_room_and_reload("aaaaaa111111")

    def test_bridge_profiles_receive_streamer_name_and_default_title_template(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bridge.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "title_template": "{stem}",
                        "bilibili_cookies": "potatoflow-app/cookies/bili_cookies.json",
                        "danmaku_fonts_dir": "potatoflow-app/fonts",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "BRIDGE_CONFIG_PATH", config_path):
                rooms = [
                    dict(
                        self.rooms[0],
                        avatar_url="https://example.com/a.jpg",
                        ai_danmaku_reaction_delay_seconds=12,
                        danmaku_burn_in=True,
                    ),
                    self.rooms[1],
                ]
                manager._sync_bridge_profiles(rooms)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(
            config["title_template"],
            "{streamer}｜{ai_topic}｜{date}",
        )
        self.assertEqual(config["profiles"][0]["streamer_name"], "开播主播")
        self.assertEqual(
            config["profiles"][0]["streamer_avatar_url"],
            "https://example.com/a.jpg",
        )
        self.assertEqual(
            config["profiles"][0]["ai_danmaku_reaction_delay_seconds"],
            12,
        )
        self.assertTrue(config["profiles"][0]["danmaku_burn_in"])
        self.assertFalse(config["profiles"][1]["danmaku_burn_in"])
        self.assertEqual(
            config["bilibili_cookies"],
            str(recorder_module.APP_ROOT / "cookies" / "bili_cookies.json"),
        )
        self.assertEqual(
            config["profiles"][0]["bilibili_cookies"],
            str(recorder_module.APP_ROOT / "cookies" / "bili_cookies.json"),
        )
        self.assertEqual(
            config["danmaku_fonts_dir"],
            str(recorder_module.APP_ROOT / "fonts"),
        )

    def test_bridge_prompt_precedence_is_room_then_global_then_builtin(self):
        manager = LiveRecorderManager()
        app_config = {
            "RECORDING_AI_TITLE_PROMPT": "全局标题要求",
            "RECORDING_AI_DESCRIPTION_PROMPT": "全局简介要求",
            "RECORDING_AI_COVER_PROMPT": "",
            "RECORDING_DOTA2_COVER_LAYOUT_MODE": "fusion",
            "DANMAKU_DURATION_SECONDS": 10,
            "DANMAKU_FONT_SIZE": 42,
            "DANMAKU_OPACITY": 0.92,
            "DANMAKU_ENCODER": "cpu",
            "DANMAKU_ENCODE_PRESET": "medium",
            "DANMAKU_ENCODE_QUALITY": 20,
        }
        rooms = [
            dict(
                self.rooms[0],
                ai_title_prompt="直播间标题要求",
                ai_description_prompt="",
                ai_cover_prompt="直播间封面要求",
            ),
            dict(self.rooms[1]),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bridge.config.json"
            config_path.write_text("{}", encoding="utf-8")
            with mock.patch.object(
                recorder_module,
                "BRIDGE_CONFIG_PATH",
                config_path,
            ), mock.patch(
                "modules.config_manager.load_config",
                return_value=app_config,
            ):
                manager._sync_bridge_profiles(rooms)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(config["ai_title_prompt"], "全局标题要求")
        self.assertEqual(config["ai_description_prompt"], "全局简介要求")
        self.assertEqual(config["ai_cover_prompt"], "")
        self.assertEqual(config["dota2_cover_layout_mode"], "fusion")
        self.assertEqual(
            config["profiles"][0]["ai_title_prompt"],
            "直播间标题要求",
        )
        self.assertEqual(
            config["profiles"][0]["ai_cover_prompt"],
            "直播间封面要求",
        )
        self.assertNotIn("ai_description_prompt", config["profiles"][0])
        self.assertNotIn("ai_title_prompt", config["profiles"][1])
        self.assertNotIn("ai_description_prompt", config["profiles"][1])
        self.assertNotIn("ai_cover_prompt", config["profiles"][1])
        room_effective = bridge.effective_config(
            config,
            Path(f"clip-{recorder_module._room_file_marker(rooms[0])}.flv"),
        )
        inherited_effective = bridge.effective_config(
            config,
            Path(f"clip-{recorder_module._room_file_marker(rooms[1])}.flv"),
        )
        self.assertEqual(room_effective["ai_title_prompt"], "直播间标题要求")
        self.assertEqual(room_effective["ai_description_prompt"], "全局简介要求")
        self.assertEqual(room_effective["ai_cover_prompt"], "直播间封面要求")
        self.assertEqual(inherited_effective["ai_title_prompt"], "全局标题要求")
        self.assertEqual(inherited_effective["ai_description_prompt"], "全局简介要求")
        self.assertEqual(inherited_effective["ai_cover_prompt"], "")
        self.assertEqual(room_effective["dota2_cover_layout_mode"], "fusion")
        self.assertEqual(inherited_effective["dota2_cover_layout_mode"], "fusion")

    def test_bridge_profiles_preserve_absolute_runtime_paths(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bridge.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bilibili_cookies": "/custom/cookies.json",
                        "danmaku_fonts_dir": "/custom/fonts",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "BRIDGE_CONFIG_PATH", config_path):
                manager._sync_bridge_profiles(self.rooms)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(config["bilibili_cookies"], "/custom/cookies.json")
        self.assertEqual(config["danmaku_fonts_dir"], "/custom/fonts")

    def test_bridge_profiles_migrate_previous_default_title_template(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bridge.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "title_template": "【直播回放】{streamer}｜{ai_topic}｜{date}",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "BRIDGE_CONFIG_PATH", config_path):
                manager._sync_bridge_profiles(self.rooms)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(
            config["title_template"],
            "{streamer}｜{ai_topic}｜{date}",
        )

    def test_bridge_profiles_migrate_legacy_description_and_enable_pinned_comment(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "bridge.config.json"
            config_path.write_text(
                json.dumps({"description_template": "直播录播：{stem}"}),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "BRIDGE_CONFIG_PATH", config_path):
                manager._sync_bridge_profiles(self.rooms)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(config["description_template"], "{recording_intro}")
        self.assertTrue(config["post_description_comment"])
        self.assertTrue(config["pin_description_comment"])

    def test_headless_status_file_drives_room_state(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            status_path = Path(temp_dir) / "status.json"
            status_path.write_text(
                json.dumps(
                    {
                        "pid": 4321,
                        "updated_at": time.time(),
                        "rooms": [
                            {
                                "downloader_status": "Working",
                                "live_streamer": {
                                    "remark": "开播主播_aaaaaa",
                                    "url": "https://www.douyu.com/100",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(recorder_module, "STATUS_PATH", status_path), mock.patch.object(
                manager,
                "_pid",
                return_value=4321,
            ), mock.patch.object(manager, "list_rooms", return_value=self.rooms):
                rooms = manager.rooms_with_status()

        self.assertEqual(rooms[0]["runtime"]["state"], "recording")
        self.assertEqual(rooms[1]["runtime"]["state"], "unknown")

    def test_manager_does_not_depend_on_legacy_http_port(self):
        source = (APP_ROOT / "modules" / "live_recorder_manager.py").read_text(encoding="utf-8")

        self.assertNotIn("19159", source)
        self.assertNotIn("BILIUP_API_BASE", source)
        self.assertIn('"recorder"', source)
        self.assertIn('"--status-file"', source)

    def test_live_page_does_not_load_finished_pipeline_history(self):
        source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")

        self.assertNotIn("const jobLogStates = new Map()", source)
        self.assertNotIn("loadJobLog(", source)
        self.assertNotIn('data-role="job-select"', source)
        self.assertNotIn("bindCurrentPipeline", source)
        self.assertNotIn("当前录制流程", source)
        self.assertNotIn("最近事件", source)
        self.assertIn("generated-files-card", source)
        self.assertIn("显示该直播间最近生成的视频、XML 弹幕和 ASS", source)

    def test_recording_dark_mode_covers_stop_modal_and_mobile_progress(self):
        stylesheet = (APP_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
        tasks = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")

        self.assertIn(
            'html[data-theme="dark"] .stop-recording-modal .modal-content',
            stylesheet,
        )
        self.assertIn(
            'html[data-theme="dark"] .delete-room-modal .modal-content',
            stylesheet,
        )
        self.assertIn(
            'html[data-theme="dark"] .recording-task-card .recording-progress-trigger',
            tasks,
        )
        self.assertIn(
            'html[data-theme="dark"] #recordingJobDetailModal .recording-burn-live',
            tasks,
        )
        self.assertIn(
            'html[data-theme="dark"] #recordingJobDetailModal .recording-burn-live .progress',
            tasks,
        )
        self.assertIn("{{ job.progress_label }}", tasks)

    def test_recording_details_show_partition_names_and_hide_empty_ai_fields(self):
        tasks = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")
        app_source = (APP_ROOT / "app.py").read_text(encoding="utf-8")
        bridge_source = (APP_ROOT / "bridge.py").read_text(encoding="utf-8")

        self.assertIn("bilibili_partition_names=_build_bilibili_partition_name_map()", app_source)
        self.assertIn("const recordingPartitionNames = {{ bilibili_partition_names | tojson }};", tasks)
        self.assertIn("recordingPartitionNames[String(value)]", tasks)
        self.assertIn("Math.round(confidence * 100)", tasks)
        self.assertIn("rule_fallback: '规则兜底'", tasks)
        self.assertIn("shouldShowRecordingDetail", tasks)
        self.assertIn("unverified_hero_description_removed: '已清理未验证英雄描述'", tasks)
        self.assertIn("streamer_neutral: '对局中立装备'", tasks)
        self.assertIn("streamer_scepter: '已有 A 杖'", tasks)
        self.assertIn("streamer_shard: '已有魔晶'", tasks)
        self.assertGreaterEqual(bridge_source.count('"streamer_neutral"'), 2)

    def test_recording_cover_refreshes_when_pipeline_exposes_generated_image(self):
        tasks = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")

        self.assertIn('data-recording-cover-available="{{ 1 if job.cover_available else 0 }}"', tasks)
        self.assertIn('data-recording-cover-version="{{ job.cover_updated_at }}"', tasks)
        self.assertIn("scheduleRecordingCoverRefresh(jobId)", tasks)
        self.assertIn("await refreshTasksData(true)", tasks)
        self.assertIn("if (refreshInProgress)", tasks)
        self.assertIn("window.setTimeout(refreshWhenIdle, 100)", tasks)
        self.assertNotIn(
            "root.dataset.recordingCoverAvailable = coverAvailable",
            tasks,
        )
        self.assertNotIn(
            "root.dataset.recordingCoverVersion = coverVersion",
            tasks,
        )

    def test_live_room_files_and_selected_room_refresh_without_page_reload(self):
        template = (APP_ROOT / "templates" / "live_recording.html").read_text(
            encoding="utf-8"
        )

        self.assertIn('data-generated-files-room="{{ room.id }}"', template)
        self.assertIn("function renderRoomFileLists()", template)
        self.assertIn("list.replaceChildren(...nextRows)", template)
        self.assertIn("existing?.dataset.fileSignature === fileSignature", template)
        self.assertIn("loadFiles({silent: true})", template)
        self.assertIn("window.setInterval(refreshLiveRecordingPage, 5000)", template)
        self.assertIn("function selectRoom(roomId, updateLocation = true)", template)
        self.assertIn('data-room-uid="{{ room.uid }}"', template)
        self.assertIn("url.searchParams.set('room', selectedItem.dataset.roomUid)", template)
        self.assertNotIn("selectedItem.dataset.roomUid || roomId", template)
        self.assertIn('data-action="refresh-live-recording"', template)
        self.assertNotIn(
            "href=\"{{ url_for('live_recording') }}\"><i class=\"bi bi-arrow-clockwise\"></i> 刷新",
            template,
        )

    def test_room_uid_prefers_platform_room_id_and_falls_back_to_url(self):
        self.assertEqual(
            LiveRecorderManager.room_uid({
                "id": "internal-uuid",
                "platform_room_id": "9999",
                "url": "https://www.douyu.com/100",
            }),
            "9999",
        )
        self.assertEqual(
            LiveRecorderManager.room_uid({
                "id": "internal-uuid",
                "url": "https://live.bilibili.com/200?from=search",
            }),
            "200",
        )
        self.assertEqual(
            LiveRecorderManager.room_uid({"id": "internal-uuid"}),
            "",
        )

    def test_pipeline_jobs_expose_unified_task_metadata(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "fingerprint-123",
                        "/data/recordings/Alice_abcdef2026-07-23_09-00-00.flv",
                        "bilibili",
                        "completed",
                        1,
                        json.dumps({"bilibili": {"bvid": "BV1potato", "url": "https://www.bilibili.com/video/BV1potato"}}),
                        None,
                        "2026-07-23T01:00:00+00:00",
                        "2026-07-23T02:00:00+00:00",
                    ),
                )
                for stage in ("detect", "record", "ass", "ai", "upload"):
                    details = (
                        {"video_duration_seconds": 647.4}
                        if stage == "ass"
                        else {"title": "【直播回放】Alice｜测试主题｜2026-07-23"}
                        if stage == "upload"
                        else {}
                    )
                    db.execute(
                        "INSERT INTO upload_stages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "fingerprint-123", stage, "completed", json.dumps(details),
                            None, None, None, "2026-07-23T02:00:00+00:00",
                        ),
                    )
            rooms = [{
                "id": "abcdef123456",
                "name": "Alice",
                "avatar_url": "https://example.com/alice.jpg",
                "platform": "bilibili",
            }]
            with mock.patch.object(manager, "_pipeline_state_path", return_value=state_path), mock.patch.object(
                manager, "list_rooms", return_value=rooms
            ):
                jobs = manager.pipeline_jobs()
            with closing(sqlite3.connect(state_path)) as db, db:
                persisted_display_id = db.execute(
                    "SELECT display_id FROM recording_display_ids WHERE fingerprint = ?",
                    ("fingerprint-123",),
                ).fetchone()[0]

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source"], "recording")
        self.assertEqual(jobs[0]["display_id"], "BL-ALICE-0723-001")
        self.assertEqual(jobs[0]["room_name"], "Alice")
        self.assertIn("bilibili_account_avatar_url", jobs[0])
        self.assertEqual(jobs[0]["bvid"], "BV1potato")
        self.assertTrue(jobs[0]["cover_available"])
        self.assertTrue(jobs[0]["cover_route_available"])
        self.assertFalse(jobs[0]["local_cover_available"])
        self.assertEqual(jobs[0]["completed_stages"], 5)
        self.assertEqual(jobs[0]["progress_label"], "全部处理完成")
        self.assertEqual(jobs[0]["title"], "【直播回放】Alice｜测试主题｜2026-07-23")
        self.assertEqual(jobs[0]["duration_seconds"], 647)
        self.assertEqual(jobs[0]["duration_text"], "10:47")
        self.assertEqual(persisted_display_id, "BL-ALICE-0723-001")

    def test_pipeline_job_finds_records_older_than_the_latest_hundred(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                for index in range(101):
                    fingerprint = f"{index:064x}"
                    timestamp = f"2026-07-{1 + index // 24:02d}T{index % 24:02d}:00:00+00:00"
                    db.execute(
                        "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', 'failed', ?, ?)",
                        (fingerprint, f"/data/recordings/job-{index}.flv", timestamp, timestamp),
                    )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                oldest = manager.pipeline_job(f"{0:064x}")

        self.assertIsNotNone(oldest)
        self.assertEqual(oldest["id"], f"{0:064x}")

    def test_pipeline_room_filter_is_applied_before_limit(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                for index in range(50):
                    fingerprint = f"{index + 1:064x}"
                    timestamp = f"2026-08-06T12:{59 - index:02d}:00+00:00"
                    db.execute(
                        "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', 'failed', ?, ?)",
                        (fingerprint, f"/data/recordings/Other-job-{index}.flv", timestamp, timestamp),
                    )
                target_id = "f" * 64
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', 'failed', ?, ?)",
                    (
                        target_id,
                        "/data/recordings/TargetStreamer-old.flv",
                        "2026-08-05T10:00:00+00:00",
                        "2026-08-05T10:00:00+00:00",
                    ),
                )

            rooms = [{
                "id": "target-room",
                "name": "TargetStreamer",
                "avatar_url": "",
                "platform": "douyu",
            }]
            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=rooms):
                jobs = manager.pipeline_jobs(50, room_id="target-room")

        self.assertEqual([job["id"] for job in jobs], [target_id])

    def test_pipeline_display_ids_use_stable_daily_sequence(self):
        manager = LiveRecorderManager()
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute(
                """CREATE TABLE uploads (
                    fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                    created_at TEXT
                )"""
            )
            db.executemany(
                "INSERT INTO uploads VALUES (?, ?, ?, ?)",
                [
                    (
                        "first",
                        "/data/recordings/YYF_abcdef2026-07-28_09-00-00.flv",
                        "bilibili",
                        "2026-07-28T01:00:00+00:00",
                    ),
                    (
                        "second",
                        "/data/recordings/YYF_abcdef2026-07-28_10-00-00.flv",
                        "bilibili",
                        "2026-07-28T02:00:00+00:00",
                    ),
                ],
            )
            markers = [{
                "id": "room-1",
                "name": "YYF",
                "avatar_url": "",
                "platform": "douyu",
                "marker": "YYF",
            }]
            assigned = manager._ensure_pipeline_display_ids(db, markers)
            self.assertEqual(assigned["first"], "DYU-YYF-0728-001")
            self.assertEqual(assigned["second"], "DYU-YYF-0728-002")

            markers[0]["name"] = "YYF-Renamed"
            assigned_again = manager._ensure_pipeline_display_ids(db, markers)
            self.assertEqual(assigned_again, assigned)

    def test_pipeline_cover_fetches_bilibili_cover_by_bvid_and_caches_it(self):
        manager = LiveRecorderManager()
        fingerprint = "a" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            roots = {
                "recordings": root / "recordings",
                "artifacts": root / "artifacts",
            }
            job = {
                "bvid": "BV1potato",
                "bilibili_cover_url": "",
                "review_override": {},
                "stages": [],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_recording_file_roots", return_value=roots
            ), mock.patch.object(
                recorder_module,
                "_response_json",
                return_value={"data": {"pic": "https://i0.hdslb.com/cover.jpg"}},
            ) as response_json, mock.patch.object(
                recorder_module,
                "_open_url",
                return_value=(b"\xff\xd8\xff" + b"x" * 128, "https://i0.hdslb.com/cover.jpg"),
            ) as open_url:
                first = manager.pipeline_cover(fingerprint)
                second = manager.pipeline_cover(fingerprint)

            self.assertEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertEqual(first.read_bytes(), b"\xff\xd8\xff" + b"x" * 128)
            response_json.assert_called_once()
            open_url.assert_called_once()

    def test_pipeline_cover_reads_independent_stage_paths_before_upload_finishes(self):
        manager = LiveRecorderManager()
        fingerprint = "d" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            roots = {
                "recordings": root / "recordings",
                "artifacts": root / "artifacts",
            }
            roots["recordings"].mkdir()
            roots = {key: path.resolve() for key, path in roots.items()}
            cover16 = roots["recordings"] / "clip.jpg"
            cover43 = roots["recordings"] / "clip_4x3.png"
            cover16.write_bytes(b"16x9-cover")
            cover43.write_bytes(b"4x3-cover")
            job = {
                "bvid": "",
                "review_override": {},
                "stages": [
                    {
                        "key": "cover_16x9",
                        "details": {"ai_cover_16x9_path": str(cover16)},
                    },
                    {
                        "key": "cover_4x3",
                        "details": {"ai_cover_4x3_path": str(cover43)},
                    },
                ],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_recording_file_roots", return_value=roots
            ):
                resolved16 = manager.pipeline_cover(fingerprint, "16x9")
                resolved43 = manager.pipeline_cover(fingerprint, "4x3")

        self.assertEqual(resolved16, cover16.resolve())
        self.assertEqual(resolved43, cover43.resolve())

    def test_pipeline_cover_corrects_cached_extension_from_image_content(self):
        manager = LiveRecorderManager()
        fingerprint = "b" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            roots = {
                "recordings": root / "recordings",
                "artifacts": root / "artifacts",
            }
            cache_dir = roots["artifacts"] / "task-covers"
            cache_dir.mkdir(parents=True)
            wrong_path = cache_dir / f"{fingerprint}.jpg"
            wrong_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 128)
            job = {
                "bvid": "BV1potato",
                "bilibili_cover_url": "",
                "review_override": {},
                "stages": [],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_recording_file_roots", return_value=roots
            ):
                corrected = manager.pipeline_cover(fingerprint)

            self.assertEqual(corrected.suffix, ".png")
            self.assertTrue(corrected.is_file())
            self.assertFalse(wrong_path.exists())

    def test_pipeline_cover_fetches_remote_four_by_three_cover(self):
        manager = LiveRecorderManager()
        fingerprint = "c" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            roots = {
                "recordings": root / "recordings",
                "artifacts": root / "artifacts",
            }
            job = {
                "bvid": "BV1potato",
                "bilibili_cover43_url": "https://i0.hdslb.com/cover43.png",
                "review_override": {},
                "stages": [],
            }
            with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
                manager, "_recording_file_roots", return_value=roots
            ), mock.patch.object(
                recorder_module,
                "_open_url",
                return_value=(b"\x89PNG\r\n\x1a\n" + b"x" * 128, "https://i0.hdslb.com/cover43.png"),
            ):
                cover = manager.pipeline_cover(fingerprint, "4x3")

            self.assertEqual(
                cover,
                (roots["artifacts"] / "task-covers" / f"{fingerprint}-4x3.png").resolve(),
            )
            self.assertTrue(cover.is_file())

    def test_pipeline_jobs_accept_biliup_speed_field(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "a" * 64
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 2, '{}', NULL, ?, ?)",
                    (
                        fingerprint,
                        "/data/recordings/test.flv",
                        "2026-07-27T13:00:00+00:00",
                        "2026-07-27T13:00:00+00:00",
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'running', ?, NULL, NULL, NULL, ?)",
                    (
                        fingerprint,
                        json.dumps(
                            {
                                "upload_progress": {
                                    "uploaded_bytes": 50 * 1024 * 1024,
                                    "total_bytes": 100 * 1024 * 1024,
                                    "speed_bytes_per_sec": 5 * 1024 * 1024,
                                    "peak_speed_bytes_per_second": 8 * 1024 * 1024,
                                    "eta_seconds": 10,
                                    "percent": 50,
                                }
                            }
                        ),
                        "2026-07-27T13:00:00+00:00",
                    ),
                )
            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                job = manager.pipeline_jobs()[0]

        self.assertIn("当前速度：5.0MB/s", job["upload_progress_text"])
        self.assertIn("最高速度：8.0MB/s", job["upload_progress_text"])

    def test_completed_pipeline_job_shows_processing_duration_instead_of_speed(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "b" * 64
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                created_at = "2026-07-31T05:00:00+00:00"
                completed_at = "2026-07-31T06:02:03+00:00"
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'completed', 1, '{}', NULL, ?, ?)",
                    (fingerprint, "/data/recordings/test.flv", created_at, completed_at),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'completed', ?, NULL, ?, ?, ?)",
                    (
                        fingerprint,
                        json.dumps({
                            "upload_progress": {
                                "uploaded_bytes": 100 * 1024 * 1024,
                                "total_bytes": 100 * 1024 * 1024,
                                "speed_bytes_per_second": 3 * 1024 * 1024,
                                "peak_speed_bytes_per_second": 12 * 1024 * 1024,
                                "eta_seconds": 0,
                            },
                            "peak_speed_bytes_per_second": 12 * 1024 * 1024,
                        }),
                        created_at,
                        completed_at,
                        completed_at,
                    ),
                )
            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                job = manager.pipeline_jobs()[0]

        self.assertEqual(job["upload_progress_text"], "最高上传速度：12.0MB/s")
        self.assertEqual(
            job["processing_duration_text"],
            "任务处理时长：1小时 2分 3秒",
        )

    def test_upload_queue_positions_and_paused_job_can_be_deleted(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            first_id, second_id = "a" * 64, "b" * 64
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                for index, fingerprint in enumerate((first_id, second_id), 1):
                    updated_at = f"2026-07-26T01:00:0{index}+00:00"
                    db.execute(
                        "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                        (fingerprint, f"/data/recordings/{fingerprint}.flv", updated_at, updated_at),
                    )
                    db.execute(
                        "INSERT INTO upload_stages VALUES (?, 'upload', 'queued', ?, NULL, NULL, NULL, ?)",
                        (
                            fingerprint,
                            json.dumps({"worker_pid": 999999}),
                            updated_at,
                        ),
                    )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                jobs = manager.pipeline_jobs()
                positions = {
                    job["id"]: job["upload_queue_position"]
                    for job in jobs
                }
                self.assertEqual(positions[first_id], 1)
                self.assertEqual(positions[second_id], 2)
                labels = {job["id"]: job["progress_label"] for job in jobs}
                self.assertEqual(labels[first_id], "等待投稿队列（第 1 位）")
                self.assertEqual(labels[second_id], "等待投稿队列（第 2 位）")
                self.assertTrue(manager.pause_pipeline_job(first_id))
                paused = manager.pipeline_job(first_id)
                self.assertTrue(paused["paused"])
                self.assertTrue(paused["retryable"])
                self.assertFalse(paused["pausable"])
                manager.delete_pipeline_job(first_id)
                self.assertIsNone(manager.pipeline_job(first_id))

    def test_burn_queue_is_exposed_as_queued_instead_of_processing(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "d" * 64
            updated_at = "2026-08-11T01:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (fingerprint, "/data/recordings/test.flv", updated_at, updated_at),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'burn', 'queued', '{}', NULL, NULL, NULL, ?)",
                    (fingerprint, updated_at),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                job = manager.pipeline_jobs()[0]

        self.assertTrue(job["burn_queued"])
        self.assertEqual(job["progress_label"], "烧录排队中")
        tasks_template = (
            Path(__file__).resolve().parents[1] / "potatoflow-app" / "templates" / "tasks.html"
        ).read_text(encoding="utf-8")
        self.assertIn("投稿排队中", tasks_template)
        self.assertIn("AI 简介排队中", tasks_template)
        self.assertIn("烧录排队中", tasks_template)

    def test_failed_stage_takes_priority_over_stale_queued_stage(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "7" * 64
            updated_at = "2026-08-11T01:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (fingerprint, "/data/recordings/test.flv", updated_at, updated_at),
                )
                db.executemany(
                    "INSERT INTO upload_stages VALUES (?, ?, ?, '{}', ?, NULL, NULL, ?)",
                    [
                        (fingerprint, "ai", "failed", "AI 失败", updated_at),
                        (fingerprint, "burn", "queued", None, updated_at),
                    ],
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                job = manager.pipeline_jobs()[0]

        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["burn_queued"])
        self.assertEqual(job["progress_label"], "生成 AI 简介失败")

    def test_pre_upload_processing_job_can_be_paused(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "c" * 64
            updated_at = "2026-07-28T06:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, ?, NULL, ?, ?)",
                    (
                        fingerprint,
                        "/data/recordings/pre-upload.flv",
                        json.dumps({"worker_pid": 4321}),
                        updated_at,
                        updated_at,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'cover', 'running', '{}', NULL, ?, NULL, ?)",
                    (fingerprint, updated_at, updated_at),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'pending', '{}', NULL, NULL, NULL, ?)",
                    (fingerprint, updated_at),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager, "list_rooms", return_value=[]
            ), mock.patch.object(
                manager, "_terminate_pipeline_worker", return_value=4321
            ) as terminate:
                self.assertTrue(manager.pipeline_job(fingerprint)["pausable"])
                self.assertTrue(manager.pause_pipeline_job(fingerprint))
                paused = manager.pipeline_job(fingerprint)

            terminate.assert_called_once()
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(
                next(
                    stage["status"]
                    for stage in paused["stages"]
                    if stage["key"] == "cover"
                ),
                "paused",
            )
            self.assertTrue(paused["retryable"])
            self.assertFalse(paused["pausable"])

    def test_pause_does_not_change_database_when_worker_cannot_stop(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "9" * 64
            updated_at = "2026-08-06T06:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (fingerprint, "/data/recordings/active.flv", updated_at, updated_at),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'running', '{}', NULL, ?, NULL, ?)",
                    (fingerprint, updated_at, updated_at),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager, "list_rooms", return_value=[]
            ), mock.patch.object(
                manager,
                "_terminate_pipeline_worker",
                side_effect=RecorderConfigError("任务进程仍在运行"),
            ):
                with self.assertRaisesRegex(RecorderConfigError, "仍在运行"):
                    manager.pause_pipeline_job(fingerprint)

            with closing(sqlite3.connect(state_path)) as db, db:
                self.assertEqual(
                    db.execute(
                        "SELECT status FROM uploads WHERE fingerprint=?",
                        (fingerprint,),
                    ).fetchone()[0],
                    "processing",
                )
                self.assertEqual(
                    db.execute(
                        "SELECT status FROM upload_stages WHERE fingerprint=? AND stage='upload'",
                        (fingerprint,),
                    ).fetchone()[0],
                    "running",
                )

    def test_pause_reports_conflict_when_worker_changes_parent_status(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "8" * 64
            updated_at = "2026-08-06T06:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (fingerprint, "/data/recordings/active.flv", updated_at, updated_at),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'running', '{}', NULL, ?, NULL, ?)",
                    (fingerprint, updated_at, updated_at),
                )

            def worker_exits_with_failure(_job):
                with closing(sqlite3.connect(state_path)) as db, db:
                    db.execute(
                        "UPDATE uploads SET status='failed' WHERE fingerprint=?",
                        (fingerprint,),
                    )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager, "list_rooms", return_value=[]
            ), mock.patch.object(
                manager,
                "_terminate_pipeline_worker",
                side_effect=worker_exits_with_failure,
            ):
                with self.assertRaisesRegex(RecorderConfigError, "状态已变化"):
                    manager.pause_pipeline_job(fingerprint)

            with closing(sqlite3.connect(state_path)) as db:
                parent_status = db.execute(
                    "SELECT status FROM uploads WHERE fingerprint=?", (fingerprint,)
                ).fetchone()[0]
                stage_status = db.execute(
                    "SELECT status FROM upload_stages WHERE fingerprint=? AND stage='upload'",
                    (fingerprint,),
                ).fetchone()[0]
            self.assertEqual(parent_status, "failed")
            self.assertEqual(stage_status, "running")

    def test_delete_active_pipeline_job_stops_it_first(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "d" * 64
            updated_at = "2026-07-28T06:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (
                        fingerprint,
                        "/data/recordings/delete-active.flv",
                        updated_at,
                        updated_at,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'ai', 'running', '{}', NULL, ?, NULL, ?)",
                    (fingerprint, updated_at, updated_at),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager, "list_rooms", return_value=[]
            ), mock.patch.object(
                manager, "_terminate_pipeline_worker", return_value=9876
            ) as terminate:
                result = manager.delete_pipeline_job(fingerprint)
                deleted = manager.pipeline_job(fingerprint)

            terminate.assert_called_once()
            self.assertEqual(result["deleted_file_count"], 0)
            self.assertIsNone(deleted)

    def test_delete_allows_stale_processing_row_with_failed_stage(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            fingerprint = "e" * 64
            updated_at = "2026-07-28T06:00:00+00:00"
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'processing', 1, '{}', NULL, ?, ?)",
                    (
                        fingerprint,
                        "/data/recordings/stale-failed.flv",
                        updated_at,
                        updated_at,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'cover', 'failed', '{}', '封面失败', ?, ?, ?)",
                    (fingerprint, updated_at, updated_at, updated_at),
                )

            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                self.assertEqual(manager.pipeline_job(fingerprint)["status"], "failed")
                manager.delete_pipeline_job(fingerprint)
                self.assertIsNone(manager.pipeline_job(fingerprint))

    def test_failed_upload_is_scheduled_for_five_minute_auto_retry(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            failed_at = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(
                timespec="seconds"
            )
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "a" * 64,
                        "/data/recordings/test.flv",
                        "bilibili",
                        "failed",
                        1,
                        "{}",
                        "网络失败",
                        failed_at,
                        failed_at,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("a" * 64, "upload", "failed", "{}", "网络失败", failed_at, failed_at, failed_at),
                )
            with mock.patch.object(manager, "_pipeline_state_path", return_value=state_path), mock.patch.object(
                manager, "list_rooms", return_value=[]
            ):
                job = manager.pipeline_jobs()[0]

        self.assertTrue(job["auto_retry_scheduled"])
        self.assertEqual(job["auto_retry_number"], 1)
        self.assertEqual(job["auto_retry_max_retries"], 3)
        self.assertGreater(job["auto_retry_remaining_seconds"], 150)
        self.assertLessEqual(job["auto_retry_remaining_seconds"], 180)

    def test_stalled_upload_failure_waits_for_manual_retry(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.sqlite3"
            failed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', ?, ?, ?)",
                    (
                        "e" * 64,
                        "/data/recordings/stalled.flv",
                        "上传长时间无进展",
                        failed_at,
                        failed_at,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'upload', 'failed', ?, ?, ?, ?, ?)",
                    (
                        "e" * 64,
                        json.dumps({"auto_retry_disabled": True}),
                        "上传长时间无进展",
                        failed_at,
                        failed_at,
                        failed_at,
                    ),
                )
            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[]):
                job = manager.pipeline_jobs()[0]

        self.assertTrue(job["auto_retry_disabled"])
        self.assertFalse(job["auto_retry_scheduled"])
        self.assertFalse(job["auto_retry_exhausted"])

    def test_bilibili_submission_rate_limit_skips_automatic_retry(self):
        manager = LiveRecorderManager()
        key = "a" * 64
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "clip.flv"
            video.touch()
            state = bridge.StateStore(root / "state.sqlite3")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with state.connect() as db:
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', ?, ?, ?)",
                    (key, str(video), "bilibili 上传失败", now, now),
                )
            state.stage(key, "upload", "failed", error="ResponseData { code: 137022 }")
            with (
                mock.patch.object(manager, "_pipeline_state_path", return_value=state.path),
                mock.patch.object(manager, "list_rooms", return_value=[]),
                mock.patch.object(recorder_module, "DATA_ROOT", root),
                mock.patch("modules.bilibili_accounts.account_uid", return_value=""),
                mock.patch.object(recorder_module.subprocess, "Popen") as launch,
            ):
                job = manager.pipeline_job(key)
                self.assertTrue(job["upload_rate_limited"])
                self.assertFalse(job["auto_retry_scheduled"])
                self.assertFalse(manager.retry_pipeline_job(key, automatic=True))
                launch.assert_not_called()
                self.assertTrue(manager.retry_pipeline_job(key))
                launch.assert_called_once()
                self.assertTrue(video.exists())

    def test_retry_does_not_restart_paused_pre_upload_review(self):
        manager = LiveRecorderManager()
        fingerprint = "c" * 64
        job = {
            "status": "paused",
            "review_override": {
                "hold_before_cover": True,
                "pre_upload_review_requested_at": "2026-12-04T09:22:24+00:00",
                "title": "已保存的审核标题",
            },
        }
        with mock.patch.object(manager, "pipeline_job", return_value=job), mock.patch.object(
            recorder_module.subprocess, "Popen"
        ) as popen:
            self.assertFalse(manager.retry_pipeline_job(fingerprint, automatic=True))
            with self.assertRaisesRegex(RecorderConfigError, "审核页确认"):
                manager.retry_pipeline_job(fingerprint)
            popen.assert_not_called()

    def test_manual_retry_atomically_claims_task_before_starting_process(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state_path = root / "state.sqlite3"
            video = root / "recording.flv"
            video.write_bytes(b"video")
            fingerprint = "c" * 64
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute(
                    """CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    )"""
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, '{}', '上传失败', ?, ?)",
                    (fingerprint, str(video), now, now),
                )
            job = {
                "id": fingerprint,
                "status": "failed",
                "video_path": str(video),
                "attempts": 1,
                "result": {},
            }
            with mock.patch.object(
                manager, "pipeline_job", return_value=job
            ), mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                recorder_module, "DATA_ROOT", root
            ), mock.patch.object(
                recorder_module.subprocess, "Popen"
            ) as popen:
                self.assertTrue(manager.retry_pipeline_job(fingerprint))
                with self.assertRaisesRegex(RecorderConfigError, "状态已变化"):
                    manager.retry_pipeline_job(fingerprint)

            popen.assert_called_once()
            with closing(sqlite3.connect(state_path)) as db:
                status = db.execute(
                    "SELECT status FROM uploads WHERE fingerprint=?", (fingerprint,)
                ).fetchone()[0]
            self.assertEqual(status, "processing")

    def test_retry_launch_failure_restores_original_retryable_status(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state_path = root / "state.sqlite3"
            video = root / "recording.flv"
            video.write_bytes(b"video")
            fingerprint = "d" * 64
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute(
                    """CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    )"""
                )
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'paused', 1, '{}', '用户暂停', ?, ?)",
                    (fingerprint, str(video), now, now),
                )
            job = {
                "id": fingerprint,
                "status": "paused",
                "video_path": str(video),
                "attempts": 1,
                "result": {},
            }
            with mock.patch.object(
                manager, "pipeline_job", return_value=job
            ), mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                recorder_module, "DATA_ROOT", root
            ), mock.patch.object(
                recorder_module.subprocess,
                "Popen",
                side_effect=OSError("spawn failed"),
            ):
                with self.assertRaisesRegex(OSError, "spawn failed"):
                    manager.retry_pipeline_job(fingerprint)

            with closing(sqlite3.connect(state_path)) as db:
                status, error = db.execute(
                    "SELECT status, error FROM uploads WHERE fingerprint=?",
                    (fingerprint,),
                ).fetchone()
            self.assertEqual(status, "paused")
            self.assertIn("重试启动失败", error)

    def test_cleanup_retry_deletes_only_recorded_failure_without_reupload(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            recordings = root / "recordings"
            artifacts = root / "artifacts"
            recordings.mkdir()
            artifacts.mkdir()
            leftover = recordings / "leftover.flv"
            leftover.write_bytes(b"video")
            state_path = root / "state.sqlite3"
            fingerprint = "e" * 64
            cleanup = {
                "deleted": [],
                "retained": [],
                "failed": [{
                    "kind": "video",
                    "path": str(leftover),
                    "error": "permission denied",
                }],
            }
            result = {
                "bilibili": {"bvid": "BV1cleanup"},
                "source_cleanup": cleanup,
            }
            with closing(sqlite3.connect(state_path)) as db, db:
                db.executescript(
                    """
                    CREATE TABLE uploads (
                        fingerprint TEXT PRIMARY KEY, video_path TEXT, platform TEXT,
                        status TEXT, attempts INTEGER, result_json TEXT, error TEXT,
                        created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE upload_stages (
                        fingerprint TEXT, stage TEXT, status TEXT, details_json TEXT,
                        error TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
                    );
                    """
                )
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                db.execute(
                    "INSERT INTO uploads VALUES (?, ?, 'bilibili', 'failed', 1, ?, ?, ?, ?)",
                    (
                        fingerprint,
                        str(leftover),
                        json.dumps(result),
                        "cleanup failed",
                        now,
                        now,
                    ),
                )
                db.execute(
                    "INSERT INTO upload_stages VALUES (?, 'cleanup', 'failed', ?, ?, ?, ?, ?)",
                    (
                        fingerprint,
                        json.dumps(cleanup),
                        "cleanup failed",
                        now,
                        now,
                        now,
                    ),
                )
            job = {"id": fingerprint, "result": result}
            with mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(
                manager,
                "_recording_file_roots",
                return_value={"recordings": recordings, "artifacts": artifacts},
            ):
                self.assertTrue(manager._retry_pipeline_cleanup(job))

            self.assertFalse(leftover.exists())
            with closing(sqlite3.connect(state_path)) as db:
                upload_status, stored_result = db.execute(
                    "SELECT status, result_json FROM uploads WHERE fingerprint=?",
                    (fingerprint,),
                ).fetchone()
                cleanup_status = db.execute(
                    "SELECT status FROM upload_stages WHERE fingerprint=? AND stage='cleanup'",
                    (fingerprint,),
                ).fetchone()[0]
            self.assertEqual(upload_status, "completed")
            self.assertEqual(cleanup_status, "completed")
            self.assertEqual(json.loads(stored_result)["source_cleanup"]["failed"], [])

    def test_only_due_bilibili_upload_failure_is_automatically_retried(self):
        manager = LiveRecorderManager()
        due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds")
        jobs = [
            {"id": "a" * 64, "auto_retry_scheduled": True, "auto_retry_at": due},
            {"id": "b" * 64, "auto_retry_scheduled": False, "auto_retry_at": due},
        ]
        with mock.patch.object(manager, "pipeline_jobs", return_value=jobs), mock.patch.object(
            manager, "retry_pipeline_job", return_value=True
        ) as retry:
            count = manager.retry_due_upload_jobs()

        self.assertEqual(count, 1)
        retry.assert_called_once_with("a" * 64, automatic=True)

    def test_unified_task_views_include_recording_jobs(self):
        tasks_source = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")
        overview_source = (APP_ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        live_source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")

        self.assertIn("直播录播任务", tasks_source)
        self.assertIn("recording_jobs", tasks_source)
        self.assertIn("recording-retry-btn", tasks_source)
        self.assertIn("暂停录播任务失败", tasks_source)
        self.assertIn("如果任务仍在处理，将先停止当前处理进程", tasks_source)
        self.assertIn("live_recording_job_delete", tasks_source)
        self.assertIn('class="recording-progress-trigger', tasks_source)
        self.assertIn('id="recordingJobDetailModal"', tasks_source)
        self.assertIn(
            'html[data-theme="dark"] #recordingJobDetailModal .recording-detail-summary',
            tasks_source,
        )
        self.assertIn(
            'html[data-theme="dark"] #recordingJobDetailModal .recording-detail-stage',
            tasks_source,
        )
        self.assertIn("background: var(--studio-surface-raised)", tasks_source)
        self.assertIn("无损封装 MP4", tasks_source)
        self.assertIn("检查 MP4 内嵌封面", tasks_source)
        self.assertIn("清理录播源文件", tasks_source)
        self.assertIn("为什么跳过：", tasks_source)
        self.assertIn("查看生成参数、文件路径和完整 Prompt", tasks_source)
        self.assertIn("job.record_only", tasks_source)
        self.assertIn("openRecordingJobDetail", tasks_source)
        self.assertIn("完整任务日志", tasks_source)
        self.assertIn("已经上传：", tasks_source)
        self.assertIn("当前速度：", tasks_source)
        self.assertIn("最高速度：", tasks_source)
        self.assertIn("最高上传速度：", tasks_source)
        self.assertIn("剩余时间：", tasks_source)
        self.assertIn("data-recording-upload-live", tasks_source)
        self.assertIn("5 分钟后自动重试投稿", tasks_source)
        self.assertIn("auto_retry_scheduled", tasks_source)
        self.assertIn("refreshRecordingUploadMetrics", tasks_source)
        self.assertIn("applyRecordingJobProgress", tasks_source)
        self.assertIn('data-recording-job-id="{{ job.id }}"', tasks_source)
        self.assertIn("setInterval(refreshActiveRecordingDetail, 2000)", tasks_source)
        self.assertIn("previousScrollTop", tasks_source)
        self.assertIn("openStageKeys", tasks_source)
        self.assertIn("recording-task-cover", tasks_source)
        self.assertIn("recording-cover-trigger", tasks_source)
        self.assertIn("recording-cover-duration", tasks_source)
        self.assertIn("job.duration_text", tasks_source)
        self.assertIn("font-variant-numeric: tabular-nums", tasks_source)
        self.assertIn('id="recordingCoverPreviewModal"', tasks_source)
        self.assertIn("live_recording_job_cover", tasks_source)
        self.assertNotIn("url_for('live_recording', job=job.id)", tasks_source)
        self.assertNotIn("> 查看流水线</a>", tasks_source)
        self.assertNotIn("> 流水线</a>", tasks_source)
        self.assertGreaterEqual(tasks_source.count("'recording'"), 2)
        self.assertNotIn("t.source == 'recording'", overview_source)
        self.assertIn("recording_summary", overview_source)
        self.assertIn("直播录播", overview_source)
        self.assertNotIn("live_recording_job_delete", overview_source)
        self.assertNotIn('data-role="job-select"', live_source)
        self.assertNotIn("requestedPipelineJob", live_source)
        self.assertNotIn("直播结束后，该步骤会自动转入", live_source)
        self.assertIn("录制文件", live_source)
        self.assertNotIn("查看上传任务", live_source)

    def test_orphan_recording_scan_finds_only_old_unclaimed_room_videos(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            recordings = root / "recordings"
            recordings.mkdir()
            state_path = root / "state.sqlite3"
            known = recordings / "开播主播_aaaaaa2026-07-23_09-00-00.flv"
            orphan = recordings / "开播主播_aaaaaa2026-07-23_10-00-00.flv"
            recent = recordings / "开播主播_aaaaaa2026-07-23_11-00-00.flv"
            unknown = recordings / "其他主播_cccccc2026-07-23_10-00-00.flv"
            for path in (known, orphan, recent, unknown):
                path.write_bytes(b"video")
            old = time.time() - 600
            for path in (known, orphan, unknown):
                os.utime(path, (old, old))
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute("CREATE TABLE uploads (video_path TEXT NOT NULL)")
                db.execute("INSERT INTO uploads VALUES (?)", (str(known),))

            with mock.patch.object(recorder_module, "RECORDINGS_DIR", recordings), mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[self.rooms[0]]):
                candidates = manager._orphan_recording_candidates(120)

        self.assertEqual(candidates, [(orphan.resolve(), "aaaaaa111111")])

    def test_orphan_scan_skips_permanently_excluded_record_only_files(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            recordings = root / "recordings"
            recordings.mkdir()
            state_path = root / "state.sqlite3"
            excluded = recordings / "开播主播_aaaaaa2026-07-23_09-00-00.flv"
            excluded.write_bytes(b"video")
            old = time.time() - 600
            os.utime(excluded, (old, old))
            with closing(sqlite3.connect(state_path)) as db, db:
                db.execute("CREATE TABLE uploads (video_path TEXT NOT NULL)")
                db.execute(
                    """CREATE TABLE recording_exclusions (
                        video_path TEXT NOT NULL,
                        room_id TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )"""
                )
                db.execute(
                    "INSERT INTO recording_exclusions VALUES (?, ?, ?, ?)",
                    (str(excluded), "aaaaaa111111", "record_only", "now"),
                )

            with mock.patch.object(recorder_module, "RECORDINGS_DIR", recordings), mock.patch.object(
                manager, "_pipeline_state_path", return_value=state_path
            ), mock.patch.object(manager, "list_rooms", return_value=[self.rooms[0]]):
                candidates = manager._orphan_recording_candidates(120)

        self.assertEqual(candidates, [])

    def test_orphan_recordings_are_reingested_sequentially_with_room_session(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "first.flv"
            second = root / "second.flv"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            completed = mock.Mock(returncode=0)
            with mock.patch.object(
                manager,
                "_orphan_recording_candidates",
                return_value=[(first, "room-1"), (second, "room-1")],
            ), mock.patch.object(recorder_module, "APP_ROOT", root), mock.patch.object(
                recorder_module.subprocess, "run", return_value=completed
            ) as run, mock.patch.object(
                manager, "room_multipart_enabled", return_value=True
            ):
                recovered = manager.recover_orphan_recordings()

        self.assertEqual(recovered, 2)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0][-3:],
            ["--session-key", "room-1", str(first)],
        )
        self.assertEqual(
            run.call_args_list[1].args[0][-3:],
            ["--session-key", "room-1", str(second)],
        )

    def test_orphan_recordings_are_independent_when_multipart_is_disabled(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "segment.flv"
            video.write_bytes(b"video")
            with mock.patch.object(
                manager,
                "_orphan_recording_candidates",
                return_value=[(video, "room-1")],
            ), mock.patch.object(recorder_module, "APP_ROOT", root), mock.patch.object(
                recorder_module.subprocess, "run", return_value=mock.Mock(returncode=0)
            ) as run, mock.patch.object(
                manager, "room_multipart_enabled", return_value=False
            ):
                recovered = manager.recover_orphan_recordings()

        self.assertEqual(recovered, 1)
        self.assertEqual(run.call_args.args[0][-2:], ["ingest", str(video)])
        self.assertNotIn("--session-key", run.call_args.args[0])

    def test_add_room_form_supports_name_search_and_recording_settings(self):
        source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")

        self.assertNotIn('name="name"', source)
        self.assertIn("直播间链接、分享文案或主播昵称", source)
        self.assertIn('data-role="room-url" maxlength="2000"', source)
        self.assertIn("抖音可直接粘贴 App 生成的整段直播分享文案", source)
        self.assertIn("(?:bilibili|douyu|douyin)", source)
        self.assertIn("(room.web_rid || room.room_id)", source)
        self.assertIn("/live-recording/rooms/resolve", source)
        self.assertIn("/live-recording/rooms/search", source)
        self.assertIn('data-role="room-search-results"', source)
        self.assertIn("room.avatar_url", source)
        self.assertIn('name="segment_enabled"', source)
        self.assertIn('name="segment_minutes"', source)
        self.assertIn('value="60"', source)
        self.assertIn('name="multipart_enabled"', source)
        self.assertIn('name="record_only"', source)
        self.assertIn('name="danmaku_burn_in"', source)
        self.assertIn('name="recording_quality"', source)
        self.assertIn("最高 2160p", source)
        self.assertIn('value="{{ room.segment_minutes }}"', source)
        self.assertIn("整场直播不分段", source)
        self.assertNotIn("按 2.5 GB 自动分段", source)

    def test_live_room_exposes_per_room_segmentation_and_multipart_settings(self):
        settings_source = (APP_ROOT / "templates" / "settings.html").read_text(encoding="utf-8")
        live_source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")
        app_source = (APP_ROOT / "app.py").read_text(encoding="utf-8")
        style_source = (APP_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")

        self.assertNotIn('name="RECORDING_MULTIPART_ENABLED"', settings_source)
        self.assertIn('name="segment_enabled"', live_source)
        self.assertIn('name="segment_minutes"', live_source)
        self.assertIn('name="multipart_enabled"', live_source)
        self.assertIn('name="record_only"', live_source)
        self.assertIn('name="danmaku_burn_in"', live_source)
        self.assertIn('name="danmaku_settings_inherit"', live_source)
        self.assertIn('name="danmaku_duration_seconds"', live_source)
        self.assertIn('name="danmaku_encoder"', live_source)
        self.assertIn('name="recording_quality"', live_source)
        self.assertIn("录制分辨率", live_source)
        self.assertIn('data-role="recording-quality-state"', live_source)
        self.assertNotIn("已烧录弹幕", live_source)
        self.assertIn("· 烧录弹幕", live_source)
        self.assertIn("烧录 ASS 弹幕进视频", live_source)
        self.assertIn("分 P 投稿", live_source)
        self.assertIn("不分 P 投稿", live_source)
        self.assertIn('data-role="multipart-state"', live_source)
        self.assertIn("multipart?.addEventListener('change', syncState)", live_source)
        self.assertIn("仅录制，不自动投稿", live_source)
        self.assertIn("live_recording_room_recording_settings", app_source)
        self.assertIn("font-size: 14px !important", style_source)
        self.assertIn("margin-right: clamp(24px, 5vw, 90px)", style_source)
        self.assertIn("grid-template-columns: 32px minmax(0, 1fr) auto 16px", style_source)

    def test_record_only_ui_hides_upload_account_identity(self):
        live_source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")
        tasks_source = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")

        self.assertIn("{% if not room.record_only %}", live_source)
        self.assertIn('data-role="bilibili-account-field"', live_source)
        self.assertIn("accountField?.classList.toggle('d-none', recordOnlyActive)", live_source)
        self.assertIn("投稿账号", tasks_source)
        self.assertIn("recording-account-identity", tasks_source)
        self.assertIn("无需投稿", tasks_source)
        self.assertNotIn("job.bilibili_account_uid", tasks_source)

    def test_recording_queue_uses_absolute_local_time_and_explicit_bvid_label(self):
        tasks_source = (APP_ROOT / "templates" / "tasks.html").read_text(encoding="utf-8")

        self.assertIn("formatToParts(date)", tasks_source)
        self.assertIn("`${values.year}-${values.month}-${values.day} ${values.hour}:${values.minute}`", tasks_source)
        self.assertNotIn("return '刚刚'", tasks_source)
        self.assertIn("<span>BV号</span>{{ job.bvid }}", tasks_source)
        self.assertIn("recording-updated-heading", tasks_source)

    def test_archive_center_exposes_all_history_and_safe_source_replacement(self):
        template = (APP_ROOT / "templates" / "bilibili_archives.html").read_text(encoding="utf-8")
        base = (APP_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        app_source = (APP_ROOT / "app.py").read_text(encoding="utf-8")
        uploader_source = (APP_ROOT / "modules" / "bilibili_uploader.py").read_text(encoding="utf-8")

        self.assertIn("投稿中心", base)
        self.assertIn("全部历史稿件", template)
        self.assertIn('value="all"', template)
        self.assertIn("指定分P换源", template)
        self.assertIn("二次确认", template)
        self.assertIn("仅显示 ASS 烧录阶段已完成", template)
        self.assertIn("/bilibili-archives/replace", app_source)
        self.assertIn("/bilibili-archives/update", app_source)
        self.assertIn("/bilibili-archives/reply", app_source)
        self.assertIn("/bilibili-archives/delete", app_source)
        self.assertIn("编辑稿件信息", template)
        self.assertIn("同步信息并更新置顶评论", template)
        self.assertIn("sync_pinned_comment", app_source)
        self.assertIn("sync_description_comment", uploader_source)
        self.assertIn("删除这个稿件", template)
        self.assertIn("输入完整 BVID", template)
        self.assertIn("https://member.bilibili.com/x/web/archive/delete", uploader_source)
        self.assertIn("不改动封面、视频源或分P", template)
        self.assertIn("筛选当前页的标题或 BVID", template)
        self.assertIn("复制 BV 号", template)
        self.assertIn("CID {{ page.cid", template)
        self.assertIn("评论与回复", template)
        self.assertIn("category.get('items', [])", template)
        self.assertNotIn("category.items or []", template)
        self.assertIn("确认点击后立即发布到 B站", template)
        self.assertIn("B站消息中心", template)
        self.assertIn("评论 · 私信 · 点赞 · 通知", template)
        self.assertIn("message_overview", app_source)
        self.assertIn("https://member.bilibili.com/x/web/archives", uploader_source)
        self.assertIn("https://member.bilibili.com/x/vu/web/edit", uploader_source)

    def test_archive_replacement_reservation_rejects_concurrent_duplicates(self):
        manager = LiveRecorderManager()
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.sqlite3"
            barrier = threading.Barrier(2)

            def reserve():
                barrier.wait(timeout=2)
                try:
                    return manager._reserve_archive_replacement(
                        account_id="main",
                        bvid="BV1queue000",
                        page_number=1,
                        page_title="P1",
                        file_id="video-id",
                        video_name="burned.mp4",
                        video_path=str(Path(temp) / "burned.mp4"),
                    )
                except RecorderConfigError as exc:
                    return exc

            with mock.patch.object(
                manager,
                "_pipeline_state_path",
                return_value=state_path,
            ):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda _item: reserve(), range(2)))

            successful = [item for item in results if isinstance(item, str)]
            rejected = [item for item in results if isinstance(item, RecorderConfigError)]
            self.assertEqual(len(successful), 1)
            self.assertEqual(len(rejected), 1)
            with closing(sqlite3.connect(state_path)) as db:
                count = db.execute(
                    "SELECT COUNT(*) FROM bilibili_source_replacements"
                ).fetchone()[0]
            self.assertEqual(count, 1)

    def test_settings_exposes_the_real_single_upload_queue_limit(self):
        settings = (APP_ROOT / "templates" / "settings.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('name="MAX_CONCURRENT_UPLOADS" value="1"', settings)
        self.assertIn('min="1" max="1" readonly', settings)
        self.assertIn("普通投稿、录播投稿、换源和永久删除共用全局串行队列", settings)

    def test_archive_replacement_marks_reservation_failed_when_thread_cannot_start(self):
        manager = LiveRecorderManager()
        video_path = Path("/data/recordings/burned.mp4")
        with mock.patch.object(
            manager,
            "bilibili_archive_detail",
            return_value={"pages": [{"title": "P1"}]},
        ), mock.patch.object(
            manager,
            "recording_file",
            return_value=(video_path, {"id": "video-id", "name": video_path.name}),
        ), mock.patch.object(
            manager,
            "burned_replacement_videos",
            return_value=[{"id": "video-id"}],
        ), mock.patch.object(
            manager,
            "_reserve_archive_replacement",
            return_value="replacement-id",
        ), mock.patch.object(
            manager,
            "_update_archive_replacement",
        ) as update, mock.patch.object(
            recorder_module.threading,
            "Thread",
        ) as thread:
            thread.return_value.start.side_effect = RuntimeError("cannot start thread")
            with self.assertRaisesRegex(RecorderConfigError, "无法启动换源任务"):
                manager.start_archive_source_replacement(
                    account_id="main",
                    bvid="BV1test",
                    page_number=1,
                    file_id="video-id",
                    confirmation_bvid="BV1test",
                )

        update.assert_called_once_with(
            "replacement-id",
            status="failed",
            error="换源线程启动失败：cannot start thread",
        )

    def test_recording_stage_order_matches_real_burn_pipeline(self):
        source = (APP_ROOT / "modules" / "live_recorder_manager.py").read_text(
            encoding="utf-8"
        )
        template = (APP_ROOT / "templates" / "tasks.html").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            '"record", "ass", "burn", "cover", "remux", "verify", "cleanup"',
            source,
        )
        self.assertIn(
            '"detect", "record", "ass", "burn", "ai_subtitle", "evidence"',
            source,
        )
        self.assertIn("已烧录视频完成封装且校验通过后", template)
        self.assertIn("formatRecordingBurnProgress", template)
        self.assertIn("预计剩余", template)
        self.assertIn("recording-burn-live", template)

    def test_historical_archive_metadata_update_preserves_video_scope(self):
        manager = LiveRecorderManager()
        uploader = mock.Mock()
        uploader.update_uploaded_metadata.return_value = (
            True,
            {"bvid": "BV1test0000", "metadata_updated": True},
        )
        with mock.patch.object(
            manager,
            "bilibili_archive_detail",
            return_value={
                "aid": 123,
                "bvid": "BV1test0000",
                "cover": "https://example.com/cover.jpg",
            },
        ), mock.patch.object(
            manager,
            "_bilibili_archive_uploader",
            return_value=({"id": "main"}, uploader),
        ):
            result = manager.update_bilibili_archive_metadata(
                account_id="main",
                bvid="BV1test0000",
                title="新标题",
                description="新简介",
                tags=["DOTA2", "直播录播"],
                partition_id="171",
            )

        self.assertTrue(result["metadata_updated"])
        uploader.update_uploaded_metadata.assert_called_once_with(
            result={
                "aid": 123,
                "bvid": "BV1test0000",
                "cover_url": "https://example.com/cover.jpg",
            },
            title="新标题",
            description="新简介",
            tags=["DOTA2", "直播录播"],
            partition_id="171",
        )

    def test_delete_room_button_is_enabled_while_worker_runs(self):
        source = (APP_ROOT / "templates" / "live_recording.html").read_text(encoding="utf-8")

        self.assertNotIn('disabled title="请先停止录制引擎"', source)
        self.assertIn('title="删除直播间"', source)


if __name__ == "__main__":
    unittest.main()
