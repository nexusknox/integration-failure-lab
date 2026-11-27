CREATE TABLE users (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email      text NOT NULL,
    full_name  text NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Email uniqueness is case-insensitive: Alice@Example.com and alice@example.com collide.
CREATE UNIQUE INDEX users_email_lower_idx ON users (lower(email));
