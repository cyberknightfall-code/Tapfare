BEGIN;

-- Remove the legacy "PANABO TO MATI" route label carried over in the vehicles
-- table; the corridor is now DAVAO CITY TO NEW BATAAN. Non-destructive: the
-- vehicle rows and their trip/fare history are kept, only the label is renamed.
UPDATE public.vehicles
SET route_name = 'DAVAO CITY TO NEW BATAAN'
WHERE upper(route_name) LIKE '%PANABO%MATI%';

COMMIT;
