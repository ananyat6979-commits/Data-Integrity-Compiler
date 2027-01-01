-- No file says where the charged area ends, but in a zone inside it, nearly every ride that starts
-- there pays. The lowest share inside is 93%, and the highest outside is 64%.
select days.pickup_zone_id, zone_list.area, sum(days.charged_rides) as charged_rides, sum(days.rides) as rides
from {{ ref('rides_by_day') }} as days
left join {{ ref('compared_zones') }} as zone_list on days.pickup_zone_id = zone_list.zone_id
where days.file_month >= '2025-02-01'
group by all
having
    sum(days.rides) >= 1000
    and (coalesce(zone_list.area, '') = 'charged') <> (1.0 * sum(days.charged_rides) / sum(days.rides) > 0.8)
