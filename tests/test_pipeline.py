"""End-to-end pipeline tests with mocked the model / YouTube / yt-dlp."""
from __future__ import annotations

from pathlib import Path

from app.config import settings
from app.pipeline.render import validate_output
from tests.conftest import FakeGroq, FakeYouTube, make_listing


def stage_status(db, run_id):
    return {s["name"]: s["status"] for s in db.list_stages(run_id)}


def test_dry_run_end_to_end(db, make_runner):
    ctx = make_runner()
    run_id = db.create_run("manual", dry_run=True)
    assert ctx.runner.execute(run_id) == "succeeded"

    run = db.get_run(run_id)
    st = stage_status(db, run_id)
    assert st["source_selection"] == st["clip_selection"] == st["metadata"] == st["render"] == "succeeded"
    assert st["upload"] == "skipped" and st["privacy"] == "skipped"
    assert st["analytics"] == "skipped" and st["trends"] == "skipped"  # no credentials → honest skip
    assert ctx.yt.uploads == []  # dry-run never uploads
    assert ctx.downloads == ["vid00000000"]  # only the model's pick was downloaded

    # The model's decision drove the trim exactly
    assert (run["clip_start"], run["clip_end"]) == (18.0, 42.0)
    out = Path(run["output_path"])
    check = validate_output(out, 24.0)
    assert check["valid"], check["checks"]
    assert run["metadata"]["recommended_title"] == "Title B"
    assert "#Shorts" in run["metadata"]["hashtags"] and "#music" in run["metadata"]["hashtags"]
    assert any("did not listen" in l for l in run["evidence_limitations"])

    kinds = [d["kind"] for d in db.list_decisions(run_id)]
    assert kinds == ["source_selection", "clip_selection", "metadata"]
    cands = db.list_candidates(run_id)
    assert [c["rank"] for c in cands] == [1, 2, 3] and cands[0]["selected"] == 1

    # Every the model call used the configured model, medium effort and a JSON schema
    for call in ctx.llm.calls:
        assert call["reasoning_effort"] == settings.llm_effort
        assert call["response_format"]["type"] == "json_schema"
    # Clip selection is text-only: frames are not sent, and the prompt says so
    clip_call = next(c for c in ctx.llm.calls if "expert music editor" in c["messages"][0]["content"])
    assert "still frame(s) were NOT attached" in clip_call["messages"][1]["content"]
    assert all(isinstance(m["content"], str) for m in clip_call["messages"])
    # Large intermediates are cleaned after success
    assert not (Path(run["output_path"]).parent.parent / "work" / f"run_{run_id}" / "source.mp4").exists()


def test_download_failure_asks_model_for_next(db, make_runner):
    ctx = make_runner(fail_downloads=("vid00000000",))
    run_id = db.create_run("manual", dry_run=True)
    assert ctx.runner.execute(run_id) == "succeeded"
    assert ctx.downloads == ["vid00000000", "vid00000001"]
    kinds = [d["kind"] for d in db.list_decisions(run_id)]
    assert "source_reselection" in kinds
    assert db.get_run(run_id)["source_video_id"] == "vid00000001"
    statuses = {c["video_id"]: c["download_status"] for c in db.list_candidates(run_id)}
    assert statuses["vid00000000"].startswith("failed")


def test_invalid_clip_is_repaired_by_model(db, make_runner):
    ctx = make_runner(llm=FakeGroq(bad_first_clip=True))
    run_id = db.create_run("manual", dry_run=True)
    assert ctx.runner.execute(run_id) == "succeeded"
    clip_calls = [c for c in ctx.llm.calls if "expert music editor" in c["messages"][0]["content"]]
    assert len(clip_calls) == 2
    assert "failed validation" in clip_calls[1]["messages"][-1]["content"]
    run = db.get_run(run_id)
    assert 15 <= run["clip_end"] - run["clip_start"] <= 40


def test_private_upload_and_no_track_reuse(db, make_runner):
    yt = FakeYouTube()
    ctx = make_runner(youtube=yt)
    run_id = db.create_run("scheduled", dry_run=False, slot_key="2026-01-01@11:00")
    assert ctx.runner.execute(run_id) == "succeeded"
    assert len(yt.uploads) == 1
    body = yt.uploads[0]["body"]
    assert body["status"]["privacyStatus"] == "private" and "publishAt" not in body["status"]
    assert not any("iksrc" in t for t in body["snippet"]["tags"])  # no hidden marker tags any more
    up = db.upload_for_run(run_id)
    assert up["status"] == "success" and up["privacy_status"] == "private" and up["youtube_video_id"]
    assert stage_status(db, run_id)["privacy"] == "succeeded"

    # The segment is saved permanently (History tab + overlap guard)
    segs = db.segments_for_source("vid00000000")
    assert [(s["clip_start"], s["clip_end"]) for s in segs] == [(18.0, 42.0)] and segs[0]["youtube_video_id"]

    # The same part of a video is never turned into a second Short
    ctx2 = make_runner(youtube=yt, llm=FakeGroq(source_pick="vid00000000"))  # model insists on the same clip
    run2 = db.create_run("scheduled", dry_run=False, slot_key="2026-01-01@19:00")
    assert ctx2.runner.execute(run2) == "failed"
    assert len(yt.uploads) == 1

    # ...but a different, unused part of the same video can be
    ctx3 = make_runner(youtube=yt, llm=FakeGroq(clip=(45.0, 69.0), source_pick="vid00000000"))
    run3 = db.create_run("scheduled", dry_run=False, slot_key="2026-01-02@11:00")
    assert ctx3.runner.execute(run3) == "succeeded"
    assert len(yt.uploads) == 2
    assert [(s["clip_start"], s["clip_end"]) for s in db.segments_for_source("vid00000000")] == [(18.0, 42.0), (45.0, 69.0)]


def test_daily_upload_limit_is_enforced(db, make_runner, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "max_daily_uploads", 1)
    ctx = make_runner()
    r1 = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(r1) == "succeeded"
    ctx2 = make_runner(youtube=ctx.yt, llm=FakeGroq(clip=(45.0, 69.0), source_pick="vid00000000"))
    r2 = db.create_run("manual", dry_run=False)
    assert ctx2.runner.execute(r2) == "skipped"
    assert "Daily upload limit" in db.get_run(r2)["skip_reason"]
    assert len(ctx.yt.uploads) == 1


def test_privacy_verification_forces_private(db, make_runner):
    yt = FakeYouTube(privacy_after_upload="public")
    ctx = make_runner(youtube=yt)
    run_id = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(run_id) == "succeeded"
    assert yt.forced  # corrected to private
    assert ctx.notifications  # user is told


def test_no_eligible_tracks_skips_slot(db, make_runner):
    ctx = make_runner(listing=make_listing(2, durations=[10, 5000]))
    run_id = db.create_run("scheduled", dry_run=True, slot_key="2026-01-02@11:00")
    assert ctx.runner.execute(run_id) == "skipped"
    run = db.get_run(run_id)
    assert "No long public video" in run["skip_reason"]
    assert ctx.downloads == [] and ctx.llm.calls == []
    assert ctx.notifications  # needs intervention


def test_failure_is_recorded_and_retry_resumes_from_upload(db, make_runner):
    class FlakyYouTube(FakeYouTube):
        fail = True

        def upload_video(self, path, body, progress_cb=None):
            if self.fail:
                self.fail = False
                raise RuntimeError("connection reset")
            return super().upload_video(path, body, progress_cb)

    yt = FlakyYouTube()
    ctx = make_runner(youtube=yt)
    r1 = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(r1) == "failed"
    assert "connection reset" in db.get_run(r1)["error"]
    assert ctx.notifications
    n_llm = len(ctx.llm.calls)

    r2 = db.create_run("retry", dry_run=False, retry_of=r1)
    assert ctx.runner.execute(r2) == "succeeded"
    assert len(ctx.llm.calls) == n_llm  # reused decisions; no new the model calls
    assert ctx.downloads == ["vid00000000"]   # no re-download
    assert db.upload_for_run(r2)["status"] == "success"


def test_excluded_video_ids_are_never_candidates(db, make_runner, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "exclude_video_ids", {"vid00000000"})
    ctx = make_runner()
    run_id = db.create_run("manual", dry_run=True)
    assert ctx.runner.execute(run_id) == "succeeded"
    assert "vid00000000" not in {c["video_id"] for c in db.list_candidates(run_id)}
    assert ctx.downloads == ["vid00000001"]


def test_public_setting_uploads_and_verifies_public(db, make_runner, monkeypatch):
    monkeypatch.setattr(settings, "youtube_privacy", "public")
    ctx = make_runner(youtube=FakeYouTube(privacy_after_upload="public"))
    run_id = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(run_id) == "succeeded"
    assert ctx.yt.uploads[0]["body"]["status"]["privacyStatus"] == "public"
    assert db.upload_for_run(run_id)["privacy_status"] == "public" and ctx.yt.forced == []


def test_retry_stays_on_the_same_video_without_asking_the_model(db, make_runner):
    ctx = make_runner()
    first = db.create_run("manual", dry_run=True)
    db.update_run(first, status="failed", source_video_id="vid00000001", error="RuntimeError: boom")
    retry = db.create_run("retry", dry_run=True, retry_of=first)
    assert ctx.runner.execute(retry) == "succeeded"
    assert ctx.downloads == ["vid00000001"]                      # not the model's usual pick (vid00000000)
    assert db.get_run(retry)["source_video_id"] == "vid00000001"
    sel = next(d for d in db.list_decisions(retry) if d["kind"] == "source_selection")
    assert "Retrying the same video" in sel["response"]["explanation"] and sel["usage"]["calls"] == 0


def test_live_run_fails_fast_when_sign_in_expired(db, make_runner, monkeypatch, tmp_path):
    ctx = make_runner()
    monkeypatch.setattr(settings, "google_token_file", tmp_path / "token.json")
    (tmp_path / "token.expired.json").write_text("{}")
    run_id = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(run_id) == "failed"
    assert db.get_run(run_id)["error"].startswith("YouTubeAuthError: YouTube sign-in expired")
    assert ctx.downloads == []  # nothing was processed for nothing


def test_uploaded_short_is_added_to_the_chosen_playlist(db, make_runner, monkeypatch):
    yt = FakeYouTube()
    yt.playlist_adds = []
    ctx = make_runner(youtube=yt)
    monkeypatch.setattr(settings, "youtube_playlist", "Glimpses!")
    run_id = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(run_id) == "succeeded"
    vid = db.get_run(run_id)["youtube_video_id"]
    assert yt.playlist_adds == [("PLglimpses", vid)] and stage_status(db, run_id)["playlist"] == "succeeded"


def test_missing_playlist_never_fails_the_run(db, make_runner, monkeypatch):
    yt = FakeYouTube()
    yt.playlist_adds = []
    ctx = make_runner(youtube=yt)
    monkeypatch.setattr(settings, "youtube_playlist", "Does Not Exist")
    run_id = db.create_run("manual", dry_run=False)
    assert ctx.runner.execute(run_id) == "succeeded"
    assert yt.playlist_adds == [] and stage_status(db, run_id)["playlist"] == "skipped"
