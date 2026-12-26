-- Synthetic in-memory fixture only. All timings, tokens and prices are illustrative.
CREATE TABLE consultation_sessions (id, status, created_at);
CREATE TABLE audio_files (session_id, stored_relpath, duration_ms);
CREATE TABLE transcripts (id, session_id, is_mock);
CREATE TABLE transcript_segments (id, transcript_id, seq, text, speaker, live_role, start_ms, end_ms);
CREATE TABLE structured_dialogues (session_id, turns, is_mock);
CREATE TABLE record_drafts (id, session_id, is_mock);
CREATE TABLE draft_fields (draft_id, value, source_segment_ids);
CREATE TABLE processing_jobs (session_id, created_at, started_at, finished_at, operation, status, metrics);
CREATE TABLE advisor_runs (id, session_id, started_at, finished_at, status, metrics);
CREATE TABLE timing_events (session_id, segment_id, event, at, run_id);

INSERT INTO consultation_sessions VALUES ('sample','draft_ready','2026-01-01');
INSERT INTO audio_files VALUES ('sample','synthetic.wav',8000);
INSERT INTO transcripts VALUES ('t','sample',1);
INSERT INTO transcript_segments VALUES
    ('s0','t',0,'哪里不舒服？','未知','{"role":"医生"}',20,2200),
    ('s1','t',1,'咳嗽两天。','未知',NULL,3100,5300);
INSERT INTO record_drafts VALUES ('d','sample',1);
INSERT INTO draft_fields VALUES ('d','咳嗽两天','["s1"]'), ('d','未提及','[]');
INSERT INTO processing_jobs VALUES
    ('sample',1,'2026-01-01 00:00:00','2026-01-01 00:00:09','transcribe','succeeded','{"billed_duration_seconds":8}'),
    ('sample',2,'2026-01-01 00:00:10','2026-01-01 00:00:13.500','generate','succeeded',
     '{"cost_status":"estimated","estimated_cost_cny":0.003,"usage":{"prompt_tokens":130,"completion_tokens":80}}');
INSERT INTO advisor_runs VALUES ('r','sample','2026-01-01 00:00:06','2026-01-01 00:00:07.500','succeeded',
    '{"cost_status":"estimated","estimated_cost_cny":0.002,"usage":{"prompt_tokens":100,"completion_tokens":40}}');
INSERT INTO timing_events VALUES
    ('sample','s0','speech_end','2026-01-01 00:00:02.200',NULL),
    ('sample','s0','segment_received','2026-01-01 00:00:02.470',NULL),
    ('sample','s0','segment_saved','2026-01-01 00:00:02.500',NULL),
    ('sample','s0','transcript_visible','2026-01-01 00:00:03.020',NULL),
    ('sample','s1','speech_end','2026-01-01 00:00:05.300',NULL),
    ('sample','s1','segment_received','2026-01-01 00:00:05.600',NULL),
    ('sample','s1','segment_saved','2026-01-01 00:00:05.640',NULL),
    ('sample','s1','transcript_visible','2026-01-01 00:00:06.100',NULL),
    ('sample','s1','advice_visible','2026-01-01 00:00:08.200','r');
