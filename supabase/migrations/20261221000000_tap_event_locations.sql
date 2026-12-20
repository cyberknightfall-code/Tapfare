BEGIN;

-- Rider-facing location labels. The lat/lng columns stay internal-only (used
-- for distance-based fares) and are never shown to riders; the City / Barangay
-- / Purok strings below are what the rider and operator see.

ALTER TABLE public.tap_events
    ADD COLUMN IF NOT EXISTS city text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS barangay text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS purok text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS location_name text NOT NULL DEFAULT '';

ALTER TABLE public.trips
    ADD COLUMN IF NOT EXISTS origin_city text,
    ADD COLUMN IF NOT EXISTS origin_barangay text,
    ADD COLUMN IF NOT EXISTS origin_purok text,
    ADD COLUMN IF NOT EXISTS origin_location text,
    ADD COLUMN IF NOT EXISTS dest_city text,
    ADD COLUMN IF NOT EXISTS dest_barangay text,
    ADD COLUMN IF NOT EXISTS dest_purok text,
    ADD COLUMN IF NOT EXISTS dest_location text;

-- Drop legacy numeric stop columns if an earlier schema introduced them.
ALTER TABLE public.tap_events DROP COLUMN IF EXISTS stop_id;
ALTER TABLE public.tap_events DROP COLUMN IF EXISTS stop_index;
ALTER TABLE public.trips DROP COLUMN IF EXISTS origin_stop_id;
ALTER TABLE public.trips DROP COLUMN IF EXISTS dest_stop_id;

COMMIT;
