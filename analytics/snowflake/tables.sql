-- Run by history.py. The names are the city's own, and the types are wide enough for every file.
create schema if not exists raw;

create stage if not exists raw.files;

create table if not exists raw.taxi_rides (
    file_name varchar,
    vendorid number,
    tpep_pickup_datetime timestamp_ntz,
    tpep_dropoff_datetime timestamp_ntz,
    passenger_count float,
    trip_distance float,
    ratecodeid float,
    store_and_fwd_flag varchar,
    pulocationid number,
    dolocationid number,
    payment_type number,
    fare_amount float,
    extra float,
    mta_tax float,
    tip_amount float,
    tolls_amount float,
    improvement_surcharge float,
    total_amount float,
    congestion_surcharge float,
    airport_fee float,
    cbd_congestion_fee float,
    request_source varchar
);
