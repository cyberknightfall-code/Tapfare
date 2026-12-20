-- Dedicated login for sari-sari store reload agents.
--
-- Store phones sign in with their own agent_id + PIN and receive an opaque
-- Bearer session token, so the master OPERATOR_API_KEY never leaves operator
-- devices. PINs are hashed with scrypt + a random per-agent salt (salt$hex);
-- only the SHA-256 hash of each session token is stored so a store can be
-- revoked instantly without touching any other store.
BEGIN;

ALTER TABLE public.reload_agents
    ADD COLUMN IF NOT EXISTS pin_hash text NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS public.agent_sessions (
    token_hash text PRIMARY KEY,
    agent_id text NOT NULL REFERENCES public.reload_agents(agent_id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS agent_sessions_agent_id_idx ON public.agent_sessions(agent_id);

COMMIT;
