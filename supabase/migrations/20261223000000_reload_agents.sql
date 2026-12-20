-- Partner sari-sari store reload agents.
--
-- Money is stored as integer centavos (load_quota_cents, face_value_cents,
-- amount_paid_cents, discount_earned_cents) to match the existing
-- cards.balance_cents / ledger_entries.amount_cents convention. Booleans are
-- stored as integer 0/1 to match the existing is_active columns.
BEGIN;

CREATE TABLE IF NOT EXISTS public.reload_agents (
    agent_id text PRIMARY KEY,
    store_name text NOT NULL,
    location_name text NOT NULL,
    discount_rate numeric(5, 4) NOT NULL DEFAULT 0.0200,
    load_quota_cents bigint NOT NULL DEFAULT 0 CHECK (load_quota_cents >= 0),
    is_active integer NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.agent_float_purchases (
    purchase_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    reference_id text UNIQUE NOT NULL,
    agent_id text NOT NULL REFERENCES public.reload_agents(agent_id),
    face_value_cents bigint NOT NULL CHECK (face_value_cents > 0),
    amount_paid_cents bigint NOT NULL CHECK (amount_paid_cents > 0),
    discount_earned_cents bigint NOT NULL CHECK (discount_earned_cents >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
