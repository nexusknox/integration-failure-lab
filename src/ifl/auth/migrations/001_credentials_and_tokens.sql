CREATE TABLE credentials (
    username      text PRIMARY KEY CHECK (username ~ '^[a-z0-9_.-]{3,64}$'),
    password_hash text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- Only an HMAC of each token is stored; a database leak does not leak usable tokens.
CREATE TABLE tokens (
    token_hash text PRIMARY KEY,
    username   text NOT NULL REFERENCES credentials (username) ON DELETE CASCADE,
    issued_at  timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

CREATE INDEX tokens_expires_at_idx ON tokens (expires_at);
