CREATE TABLE IF NOT EXISTS videos (
    id                  SERIAL PRIMARY KEY,
    company_name        TEXT NOT NULL UNIQUE,
    file_path           TEXT NOT NULL,
    video_url           TEXT NOT NULL,
    sidecar_path        TEXT,
    processed_file_path TEXT,
    processed_video_url TEXT,
    processing_status   TEXT NOT NULL DEFAULT 'none',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE videos ADD COLUMN IF NOT EXISTS sidecar_path TEXT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_file_path TEXT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS processing_status TEXT NOT NULL DEFAULT 'none';

CREATE TABLE IF NOT EXISTS jobs (
    id                  SERIAL PRIMARY KEY,
    video_id            INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    company_name        TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',
    input_path          TEXT NOT NULL,
    sidecar_path        TEXT,
    output_path         TEXT,
    processed_video_url TEXT,
    base_url            TEXT,
    error_message       TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS companies (
    id                  SERIAL PRIMARY KEY,
    company_name        TEXT NOT NULL UNIQUE,
    language            TEXT,
    country             TEXT,
    postcode            TEXT,
    city                TEXT,
    street              TEXT,
    house_no            TEXT,
    web                 TEXT,
    status              INTEGER,
    impressum_url       TEXT,
    legal_name          TEXT,
    postal_address      TEXT,
    handelsregister     TEXT,
    vat_number          TEXT,
    phone               TEXT,
    email               TEXT,
    responsible_person  TEXT,
    raw_json            JSONB,
    link_token          TEXT UNIQUE,
    video_opened        INTEGER NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE companies ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS pipeline_state (
    id          SERIAL PRIMARY KEY,
    company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    stage       TEXT    NOT NULL CHECK (stage IN ('enrich','record','link')),
    status      TEXT    NOT NULL CHECK (status IN ('pending','running','done','skipped','failed')),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error       TEXT,
    detail      JSONB,
    UNIQUE (company_id, stage)
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          SERIAL PRIMARY KEY,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status      TEXT,
    total       INTEGER,
    summary     JSONB
);
