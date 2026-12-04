CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE sources (
    id              SERIAL PRIMARY KEY,
    slug            TEXT UNIQUE NOT NULL,
    platform_name   TEXT NOT NULL,
    state           CHAR(2) NOT NULL,
    county          TEXT,
    base_url        TEXT NOT NULL,
    is_active       BOOLEAN DEFAULT TRUE,
    last_run_at     TIMESTAMPTZ,
    last_status     TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE listings (
    id              BIGSERIAL PRIMARY KEY,
    source_id       INT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    external_id     TEXT NOT NULL,
    state           CHAR(2) NOT NULL,
    county          TEXT NOT NULL,
    title           TEXT NOT NULL,
    parcel_id       TEXT,
    acreage         NUMERIC(10, 4),
    min_bid         NUMERIC(12, 2),
    closing_at      TIMESTAMPTZ,
    url             TEXT NOT NULL,
    status          TEXT DEFAULT 'active',
    location        GEOGRAPHY(POINT, 4326),
    metadata        JSONB DEFAULT '{}'::jsonb,
    raw_hash        CHAR(64) NOT NULL,
    first_seen_at   TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (source_id, external_id)
);

CREATE INDEX idx_listings_state_county ON listings (state, county);
CREATE INDEX idx_listings_min_bid ON listings (min_bid);
CREATE INDEX idx_listings_closing_at ON listings (closing_at) WHERE status = 'active';
CREATE INDEX idx_listings_metadata_gin ON listings USING GIN (metadata);

CREATE TABLE user_alerts (
    id              BIGSERIAL PRIMARY KEY,
    user_id         UUID NOT NULL,
    states          CHAR(2)[] NOT NULL,
    counties        TEXT[],
    max_bid         NUMERIC(12, 2),
    min_acreage     NUMERIC(10, 4),
    keywords        TEXT[],
    notify_channel  TEXT NOT NULL DEFAULT 'email',
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE sent_alerts (
    user_id         UUID NOT NULL,
    listing_id      BIGINT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    alert_type      TEXT NOT NULL,
    sent_at         TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (user_id, listing_id, alert_type)
);
