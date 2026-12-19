BEGIN;

DO $$
BEGIN
    IF to_regclass('public.legacy_trips') IS NOT NULL
       AND EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = 'public'
             AND table_name = 'trips'
             AND column_name = 'rider_id'
       ) THEN
        RAISE EXCEPTION 'Both legacy_trips and the old trips table exist; resolve the legacy schema before applying this migration';
    END IF;

    IF to_regclass('public.trips') IS NOT NULL
       AND EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = 'public'
             AND table_name = 'trips'
             AND column_name = 'rider_id'
       ) THEN
        ALTER TABLE public.trips RENAME TO legacy_trips;
    END IF;
END
$$;

ALTER TABLE public.cards
    DROP CONSTRAINT IF EXISTS cards_balance_cents_check;

CREATE TABLE IF NOT EXISTS public.tap_events (
    event_id uuid PRIMARY KEY,
    card_id text NOT NULL REFERENCES public.cards(id),
    bus_id text NOT NULL,
    trip_id text NOT NULL,
    lat double precision,
    lng double precision,
    scanned_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS tap_events_card_scanned_at_idx
    ON public.tap_events(card_id, scanned_at);

CREATE TABLE IF NOT EXISTS public.trips (
    trip_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    card_id text NOT NULL REFERENCES public.cards(id),
    bus_id text NOT NULL,
    bus_trip_id text NOT NULL,
    tap_on_event_id uuid NOT NULL UNIQUE REFERENCES public.tap_events(event_id),
    tap_off_event_id uuid UNIQUE REFERENCES public.tap_events(event_id),
    origin_lat double precision,
    origin_lng double precision,
    dest_lat double precision,
    dest_lng double precision,
    distance_km numeric(8, 2),
    fare_amount numeric(10, 2),
    status text NOT NULL CHECK (status IN ('open', 'closed', 'missed_tap_off')),
    started_at timestamptz NOT NULL,
    ended_at timestamptz
);

ALTER TABLE public.trips
    ALTER COLUMN trip_id SET DEFAULT gen_random_uuid();

CREATE UNIQUE INDEX IF NOT EXISTS trips_one_open_card_run_idx
    ON public.trips(card_id, bus_id, bus_trip_id)
    WHERE status = 'open';

CREATE INDEX IF NOT EXISTS trips_open_bus_run_idx
    ON public.trips(bus_id, bus_trip_id, status);

CREATE INDEX IF NOT EXISTS trips_ended_at_idx
    ON public.trips(ended_at);

COMMIT;
