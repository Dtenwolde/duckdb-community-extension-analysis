---
title: Client downloads
sidebar_position: 4
description: Downloads of DuckDB itself across package registries - PyPI, npm, CRAN, crates.io, NuGet, conda-forge, Homebrew, Docker Hub and GitHub releases.
---

<script>
  // One colour and one axis format per channel with daily counts, shared by every chart.
  const channels = {
    pypi: { label: 'PyPI (Python)', color: '#236aa4', fmt: 'num0m' },
    npm: { label: 'npm (Node.js)', color: '#46a485', fmt: 'num1m' },
    cran: { label: 'CRAN (R)', color: '#8f3d56', fmt: 'num0k' },
    crates: { label: 'crates.io (Rust)', color: '#f4b548', fmt: 'num0k' }
  };
  // charts use the short name ("PyPI"), tables the full label ("PyPI (Python)")
  const shortName = (label) => label.split(' (')[0];
  const channelColors = Object.fromEntries(Object.values(channels).map((c) => [shortName(c.label), c.color]));
  // 3.9 before 3.10, and the grouped remainder last
  const versionOrder = (rows) =>
    [...new Set(rows.map((r) => r.python_version))].sort(
      (a, b) => (a === 'Other') - (b === 'Other') || a.localeCompare(b, undefined, { numeric: true })
    );
  const githubLabels = { stars: 'Stars', forks: 'Forks', subscribers: 'Watchers', open_issues: 'Open issues' };
  const share = (rows, key, value) => rows.find((r) => r[key] === value)?.share ?? 0;
</script>

```sql daily_totals
-- One row per channel and published day, the basis of every figure for these channels.
-- A day counts once all of the channel's packages have reported it, so a day for which
-- npm has processed only one of its two packages is not taken for a complete one.
with package_days as (
    select channel, channel_label, package, date, week_start, downloads
    from client_downloads
    where dimension = 'total'
),
package_start as (
    select channel, package, min(date) as first_date from package_days group by all
),
per_day as (
    select channel, channel_label, date, week_start, sum(downloads) as downloads, count(*) as packages
    from package_days
    group by all
)
select d.channel, d.channel_label, d.date, d.week_start, d.downloads
from per_day d
join package_start s on s.channel = d.channel and s.first_date <= d.date
group by d.channel, d.channel_label, d.date, d.week_start, d.downloads, d.packages
having count(*) = d.packages
```

```sql channel_windows
-- Registries publish daily counts late and out of order, so a window is a channel's last N
-- published days, compared with the N days before them, rather than calendar days counted
-- back from today. A window stays null until the channel has that many days of history
-- (crates.io serves 90 days; the nightly runs accumulate the rest).
with ranked as (
    select
        *,
        row_number() over (partition by channel order by date desc) as rn,
        count(*) over (partition by channel) as days_published,
        max(date) over (partition by channel) as last_date
    from ${daily_totals}
),
windows as (
    select
        channel,
        channel_label,
        last_date,
        min(date) as first_date,
        sum(downloads) filter (where rn <= 7 and days_published >= 7) as last_7d,
        sum(downloads) filter (where rn > 7 and rn <= 14 and days_published >= 14) as prev_7d,
        sum(downloads) filter (where rn <= 30 and days_published >= 30) as last_30d,
        sum(downloads) filter (where rn > 30 and rn <= 60 and days_published >= 60) as prev_30d,
        sum(downloads) filter (where rn <= 365 and days_published >= 365) as last_365d
    from ranked
    group by all
),
year_ago as (
    -- the last 30 published days, each 52 weeks earlier: the same days of the week, and
    -- only a comparison when every one of them was published
    select r.channel, sum(p.downloads) as year_ago_30d, count(p.date) as year_ago_days
    from ranked r
    left join ${daily_totals} p on p.channel = r.channel and p.date = r.date - interval 364 day
    where r.rn <= 30
    group by r.channel
)
select
    w.*,
    (w.last_7d - w.prev_7d) / nullif(w.prev_7d, 0) as growth_7d,
    (w.last_30d - w.prev_30d) / nullif(w.prev_30d, 0) as growth_30d,
    case when y.year_ago_days = 30 then (w.last_30d - y.year_ago_30d) / nullif(y.year_ago_30d, 0) end as growth_yoy
from windows w
join year_ago y using (channel)
order by w.last_7d desc
```

```sql package_windows
-- NuGet, conda-forge, Docker Hub and crates.io publish a running total per package, which is
-- recorded every night. Downloads in a window are the change of that total between two
-- snapshots, scaled from the time that passed between the two fetches to the length of the
-- window: the nightly run starts at a different hour every day, and a night can be missing.
-- These counters update in batches and can stand still for days before catching up, so a
-- window is only filled when the counter had just moved at both of its ends.
with totals as (
    select
        date,
        channel,
        package,
        value as total,
        fetched_at,
        value > lag(value) over (partition by channel, package order by date) as fresh
    from client_snapshots
    where item is null and metric in ('total_downloads', 'pull_count')
),
latest as (
    -- per registry, so that all of its packages are measured over the same nights
    select channel, max(date) as last_date from totals group by channel
),
refs as (
    -- per package, the snapshot n days before the registry's latest night, or the one before it
    select
        t.channel,
        t.package,
        w.n,
        l.last_date - to_days(w.n) as target_date,
        max(t.date) as ref_date,
        arg_max(t.total, t.date) as ref_total,
        arg_max(t.fresh, t.date) as ref_fresh,
        arg_max(t.fetched_at, t.date) as ref_fetched_at
    from totals t
    join latest l using (channel)
    cross join (select unnest([0, 7, 14, 30, 60, 365]) as n) w
    where t.date <= l.last_date - to_days(w.n)
    group by all
),
usable as (
    -- an end of a window may fall back at most three nights
    select * from refs where ref_fresh and ref_date >= target_date - interval 3 day
),
spans as (
    select
        a.channel,
        a.package,
        a.n as from_n,
        round((b.ref_total - a.ref_total) * (a.n - b.n) * 86400
            / (epoch(b.ref_fetched_at) - epoch(a.ref_fetched_at))) as downloads
    from usable a
    join usable b using (channel, package)
    join (values (7, 0), (14, 7), (30, 0), (60, 30), (365, 0)) s(from_n, to_n) on a.n = s.from_n and b.n = s.to_n
)
select
    r.channel,
    r.package,
    r.ref_date as last_date,
    r.ref_total as lifetime,
    max(s.downloads) filter (where s.from_n = 7) as last_7d,
    max(s.downloads) filter (where s.from_n = 14) as prev_7d,
    max(s.downloads) filter (where s.from_n = 30) as last_30d,
    max(s.downloads) filter (where s.from_n = 60) as prev_30d,
    max(s.downloads) filter (where s.from_n = 365) as last_365d,
    -- a package that pulls in another tracked package would count the same install twice
    not (
        (r.channel = 'nuget' and r.package in ('DuckDB.NET.Data', 'DuckDB.NET.Data.Full'))
        or (r.channel = 'conda-forge' and r.package in ('duckdb', 'duckdb-cli'))
    ) as counted
from refs r
left join spans s using (channel, package)
-- a package without a snapshot in the last 30 nights is no longer tracked
where r.n = 0 and r.ref_date >= r.target_date - interval 30 day
group by all
```

```sql registry_windows
-- One row per registry without daily counts. crates.io is left out: it has daily counts above.
with summed as (
    select
        channel,
        max(last_date) as last_date,
        case when count(last_7d) = count(*) then sum(last_7d) end as last_7d,
        case when count(prev_7d) = count(*) then sum(prev_7d) end as prev_7d,
        case when count(last_30d) = count(*) then sum(last_30d) end as last_30d,
        case when count(prev_30d) = count(*) then sum(prev_30d) end as prev_30d,
        case when count(last_365d) = count(*) then sum(last_365d) end as last_365d
    from ${package_windows}
    where counted and channel <> 'crates'
    group by channel
),
homebrew_nights as (
    select date, metric, value, max(date) over () as latest_night
    from client_snapshots
    where channel = 'homebrew'
),
homebrew as (
    -- Homebrew publishes installs over the last 30 and 365 days itself. The change compares
    -- its 30-day count with the one it published 30 days earlier, or up to three nights
    -- before that when that night is missing.
    select
        'homebrew' as channel,
        max(date) as last_date,
        null::double as last_7d,
        null::double as prev_7d,
        arg_max(value, date) filter (where metric = 'install_30d') as last_30d,
        arg_max(value, date) filter (where metric = 'install_30d'
            and date <= latest_night - interval 30 day and date >= latest_night - interval 33 day) as prev_30d,
        arg_max(value, date) filter (where metric = 'install_365d') as last_365d
    from homebrew_nights
)
select
    channel,
    case channel
        when 'nuget' then 'NuGet (.NET)'
        when 'conda-forge' then 'conda-forge'
        when 'docker' then 'Docker Hub'
        when 'homebrew' then 'Homebrew'
    end as channel_label,
    last_date,
    last_7d,
    (last_7d - prev_7d) / nullif(prev_7d, 0) as growth_7d,
    last_30d,
    (last_30d - prev_30d) / nullif(prev_30d, 0) as growth_30d,
    last_365d
from (select * from summed union all select * from homebrew)
```

```sql channel_table
select 'Daily counts, in the totals' as source, 1 as source_order, channel_label,
    last_7d, growth_7d, last_30d, growth_30d, growth_yoy, last_365d
from ${channel_windows}
union all
select 'Other registries, not in the totals', 2, channel_label,
    last_7d, growth_7d, last_30d, growth_30d, null, last_365d
from ${registry_windows}
order by source_order, last_30d desc
```

```sql combined
-- The four channels with daily counts added up. The weekly and monthly totals need every
-- channel. The yearly total adds the channels that have a full year and names the others,
-- so that none is left out without saying so.
select
    case when count(last_7d) = count(*) then sum(last_7d) end as last_7d,
    case when count(prev_7d) = count(*) then (sum(last_7d) - sum(prev_7d)) / sum(prev_7d) end as growth_7d,
    case when count(last_30d) = count(*) then sum(last_30d) end as last_30d,
    case when count(prev_30d) = count(*) then (sum(last_30d) - sum(prev_30d)) / sum(prev_30d) end as growth_30d,
    sum(last_365d) as last_365d,
    string_agg(channel_label, ' and ') filter (where last_365d is null) as missing_365d,
    'without ' || string_agg(channel_label, ' and ') filter (where last_365d is null) as note_365d,
    sum(last_30d) filter (where last_365d is null) / sum(last_30d) as missing_365d_share,
    sum(last_30d) filter (where channel = 'pypi') / sum(last_30d) as pypi_share
from ${channel_windows}
```

```sql snapshot_dates
select min(date) as first_date, max(date) as last_date from client_snapshots
```

<p class="text-sm text-base-content-muted">
  Downloads of DuckDB's own client libraries and binaries, as published by each registry. Counts are not comparable across
  channels: CI pipelines dominate PyPI and npm, Homebrew only counts opted-in installs, and conda-forge and NuGet count
  per file. The totals below add up the four channels that publish daily counts (PyPI, npm, CRAN and crates.io), and
  PyPI alone makes up <Value data={combined} column=pypi_share fmt=pct0 /> of them, so read them as download volume, not as a number of users.
</p>

<Grid cols=3 gap="16px">
  <BigValue data={combined} value=last_7d title="Total, last 7 days" fmt=num0
    comparison=growth_7d comparisonFmt=pct1 comparisonTitle="vs. previous 7 days" />
  <BigValue data={combined} value=last_30d title="Total, last 30 days" fmt=num0
    comparison=growth_30d comparisonFmt=pct1 comparisonTitle="vs. previous 30 days" />
  {#if combined[0]?.missing_365d}
  <BigValue data={combined} value=last_365d title="Total, last 365 days" fmt=num0
    comparison=note_365d comparisonDelta=false comparisonTitle="" />
  {:else}
  <BigValue data={combined} value=last_365d title="Total, last 365 days" fmt=num0 />
  {/if}
</Grid>

<DataTable data={channel_table} groupBy=source rows=all compact=true title="By channel"
  subtitle="Each window ends on the channel's latest published day. Change compares it with the window before; year over year compares the last 30 days with the same days 52 weeks earlier.">
  <Column id=channel_label title="Channel" />
  <Column id=last_7d fmt=num0 title="Last 7 days" />
  <Column id=growth_7d contentType=delta fmt=pct1 title="Change" />
  <Column id=last_30d fmt=num0 title="Last 30 days" />
  <Column id=growth_30d contentType=delta fmt=pct1 title="Change" />
  <Column id=growth_yoy contentType=delta fmt=pct0 title="Year over year" />
  <Column id=last_365d fmt=num0 title="Last 365 days" />
</DataTable>

<p class="text-xs text-base-content-muted mt-1">
  Latest day with data:
  {#each channel_windows as c, i}{i > 0 ? ' · ' : ''}{c.channel_label} {fmt(c.last_date, 'mmm d')}{/each}.
  {#if combined[0]?.missing_365d}
  A window stays empty until a channel has that many days of history:
  {#each channel_windows.filter((r) => r.last_365d == null) as r, i}{i > 0 ? ' and ' : ''}{r.channel_label} history starts on {fmt(r.first_date, 'mmm d, yyyy')}{/each}.
  Until then the 365-day total leaves {combined[0].missing_365d} out, which is {fmt(combined[0].missing_365d_share, 'pct1')} of the last 30 days.
  {/if}
</p>

<p class="text-xs text-base-content-muted mt-1">
  NuGet, conda-forge and Docker Hub only publish running totals, so their figures are differences between the nightly
  snapshots that started on {fmt(snapshot_dates[0]?.first_date, 'mmm d, yyyy')}; Homebrew publishes its own 30- and 365-day install counts.
  See <a href="#other-registries" class="underline">Other registries</a> for the packages behind them.
</p>

## Weekly downloads by channel

```sql weeks
select distinct week_start from client_downloads order by week_start
```

<div class="flex flex-wrap items-end gap-6 my-4">
  <DateRange name=range data={weeks} dates=week_start defaultValue="Last 365 Days"
    presetRanges={['Last 90 Days', 'Last 365 Days', 'All Time']} title="Period" />
</div>

```sql weekly_by_channel
-- complete weeks only: a week counts when all seven of its days have been published
with per_week as (
    select channel, channel_label, week_start, sum(downloads) as downloads, count(*) as days
    from ${daily_totals}
    where week_start between '${inputs.range.start}' and '${inputs.range.end}'
    group by all
)
select channel, channel_label, week_start, downloads
from per_week
where days = 7
order by week_start
```

```sql release_markers
-- DuckDB feature releases (vX.Y.0) published within the period, drawn on the weekly charts.
-- A period longer than about two years keeps the major versions only, so the labels stay legible.
select item as release, sub_item::date as published
from client_snapshots
where date = (select max(date) from client_snapshots)
  and channel = 'github_releases' and metric = 'release_downloads'
  and regexp_matches(item, '^v[0-9]+[.][0-9]+[.]0$')
  and sub_item::date between '${inputs.range.start}' and '${inputs.range.end}'
  and (regexp_matches(item, '^v[0-9]+[.]0[.]0$')
       or datediff('day', date '${inputs.range.start}', date '${inputs.range.end}') <= 800)
order by published
```

<Grid cols=2 gap="20px">
  {#each Object.keys(channels) as ch}
  <LineChart emptySet=pass data={weekly_by_channel.filter((r) => r.channel === ch)} x=week_start y=downloads
    title={channels[ch].label} subtitle="Downloads per week" yFmt={channels[ch].fmt}
    colorPalette={[channels[ch].color]}>
    <ReferenceLine emptySet=pass data={release_markers} x=published label=release hideValue=true />
  </LineChart>
  {/each}
</Grid>

<p class="text-xs text-base-content-muted mt-1">Dashed lines mark DuckDB feature releases. The week still being published is left out.</p>

```sql weekly_indexed
-- Every channel is scaled to 100 in the same week: the first week of the period in which as
-- many channels as possible have data. Channels with a longer history run on to its left.
with coverage as (
    select week_start, count(*) as channels from ${weekly_by_channel} group by week_start
),
base as (
    select min(week_start) as base_week
    from coverage
    where channels = (select max(channels) from coverage)
)
select
    split_part(w.channel_label, ' (', 1) as channel_name,
    w.week_start,
    b.week_start as base_week,
    100 * w.downloads / b.downloads as indexed
from ${weekly_by_channel} w
join ${weekly_by_channel} b on b.channel = w.channel and b.week_start = (select base_week from base)
order by w.week_start
```

<LineChart emptySet=pass data={weekly_indexed} x=week_start y=indexed series=channel_name yFmt=num0 handleMissing=connect
  title="Relative growth"
  subtitle="Every channel is 100 in the week of {fmt(weekly_indexed[0]?.base_week, 'mmm d, yyyy')}, the first with data for all of them"
  yAxisTitle="Index" seriesColors={channelColors} />

## Weekdays and weekends

```sql weekday_pattern
with daily as (
    select channel, channel_label, date, week_start, downloads
    from ${daily_totals}
    where week_start between '${inputs.range.start}' and '${inputs.range.end}'
),
whole_weeks as (
    -- so that every day of the week is counted equally often
    select channel, week_start from daily group by all having count(*) = 7
),
by_day as (
    select d.channel, d.channel_label, isodow(d.date) as day_number, avg(d.downloads) as downloads
    from daily d
    join whole_weeks using (channel, week_start)
    group by all
)
select
    channel,
    split_part(channel_label, ' (', 1) as channel_name,
    day_number,
    ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][day_number] as weekday,
    downloads,
    100 * downloads / avg(downloads) over (partition by channel) as indexed
from by_day
order by day_number, channel_name
```

```sql weekend_dip
select
    channel_name,
    avg(downloads) filter (where day_number <= 5) as weekday_downloads,
    avg(downloads) filter (where day_number >= 6) as weekend_downloads,
    avg(downloads) filter (where day_number >= 6) / avg(downloads) filter (where day_number <= 5) as weekend_share
from ${weekday_pattern}
group by channel_name
order by weekend_share
```

<p class="text-sm text-base-content-muted">
  Automated installs such as CI pipelines mostly run on working days, so how far a channel drops at the weekend is a
  rough gauge of how much of it is automated: the deeper the drop, the larger that share.
</p>

<Grid cols=2 gap="20px">
  <LineChart emptySet=pass data={weekday_pattern} x=weekday y=indexed series=channel_name sort=false yFmt=num0
    title="Downloads by day of the week" subtitle="A channel's average day in the period is 100"
    yAxisTitle="Index" seriesColors={channelColors} />
  <DataTable data={weekend_dip} compact=true title="Weekend against weekday"
    subtitle="Average downloads per day in the period, whole weeks only; the ratio is a weekend day against a weekday">
    <Column id=channel_name title="Channel" />
    <Column id=weekday_downloads fmt=num0 title="Weekday" />
    <Column id=weekend_downloads fmt=num0 title="Weekend day" />
    <Column id=weekend_share fmt=pct0 title="Ratio" />
  </DataTable>
</Grid>

## PyPI by Python version

```sql pypi_os
select
    case dimension_value when 'Darwin' then 'macOS' else dimension_value end as os,
    sum(downloads) / sum(sum(downloads)) over () as share,
    -- the start of the breakdown itself, whatever the period
    (select min(date) from client_downloads where channel = 'pypi' and dimension = 'os') as first_date
from client_downloads
where channel = 'pypi' and dimension = 'os'
  and week_start between '${inputs.range.start}' and '${inputs.range.end}'
group by all
order by share desc
```

```sql pypi_python
with w as (
    select week_start, dimension_value as python_version, sum(downloads) as downloads, count(distinct date) as days
    from client_downloads
    where channel = 'pypi' and dimension = 'python_minor'
      and week_start between '${inputs.range.start}' and '${inputs.range.end}'
    group by all
),
ranked as (
    select python_version, sum(downloads) as total from w group by python_version order by total desc limit 7
)
select
    w.week_start,
    case when r.python_version is not null then w.python_version else 'Other' end as python_version,
    sum(w.downloads) as downloads
from w
left join ranked r using (python_version)
where w.days = 7
group by all
order by week_start, python_version
```

{#if pypi_os.length > 0}
<p class="text-sm text-base-content-muted">
  By operating system there is little to chart: {fmt(share(pypi_os, 'os', 'Linux'), 'pct1')} of the PyPI downloads in the period
  went to Linux, {fmt(share(pypi_os, 'os', 'Windows'), 'pct1')} to Windows and {fmt(share(pypi_os, 'os', 'macOS'), 'pct1')} to macOS.
  The operating system and Python version are known from {fmt(pypi_os[0].first_date, 'mmm d, yyyy')} on.
</p>
{/if}

<AreaChart emptySet=pass data={pypi_python} x=week_start y=downloads series=python_version type=stacked100 yFmt=pct0
  seriesOrder={versionOrder(pypi_python)}
  title="PyPI downloads by Python version" subtitle="Share of weekly downloads; the seven most used versions, the rest grouped" />

## npm packages

```sql npm_packages
with w as (
    select package, week_start, sum(downloads) as downloads, count(distinct date) as days
    from client_downloads
    where channel = 'npm' and dimension = 'total'
      and week_start between '${inputs.range.start}' and '${inputs.range.end}'
    group by all
)
select package, week_start, downloads from w where days = 7 order by week_start
```

```sql npm_legacy
-- The legacy `duckdb` package only exposes point totals, so the two Node.js clients are
-- compared on the trailing 7 days that npm reports each night.
select
    date,
    max(value) filter (where package = 'duckdb') as legacy,
    max(value) filter (where package = '@duckdb/node-api') as node_api
from client_snapshots
where channel = 'npm' and metric = 'downloads_last_week'
group by date
having legacy is not null and node_api is not null
order by date
```

```sql npm_legacy_share
select date, 'duckdb (legacy)' as package, legacy as downloads from ${npm_legacy}
union all
select date, '@duckdb/node-api', node_api from ${npm_legacy}
order by date, package
```

```sql npm_legacy_now
select
    min(date) as first_date,
    arg_max(legacy, date) as legacy_now,
    arg_max(legacy / (legacy + node_api), date) as share_now,
    arg_min(legacy / (legacy + node_api), date) as share_first
from ${npm_legacy}
```

<Grid cols=2 gap="20px">
  <LineChart emptySet=pass data={npm_packages} x=week_start y=downloads series=package yFmt=num1m handleMissing=connect
    title="npm downloads per package" subtitle="Weekly, the two current packages" yAxisTitle="Downloads / week" />
  <AreaChart emptySet=pass data={npm_legacy_share} x=date y=downloads series=package type=stacked100 yFmt=pct0
    title="Legacy duckdb vs. @duckdb/node-api" subtitle="Share of downloads, trailing 7 days" />
</Grid>

{#if npm_legacy_now.length > 0 && npm_legacy_now[0].legacy_now != null}
<p class="text-xs text-base-content-muted mt-1">
  The legacy <code>duckdb</code> package still gets {fmt(npm_legacy_now[0].legacy_now, 'num0')} downloads a week, {fmt(npm_legacy_now[0].share_now, 'pct1')} of
  the two Node.js clients together, against {fmt(npm_legacy_now[0].share_first, 'pct1')} on {fmt(npm_legacy_now[0].first_date, 'mmm d, yyyy')}.
  npm publishes no daily history for it, so the comparison starts with the nightly snapshots.
</p>
{/if}

## crates.io versions

```sql crate_versions
with ranked as (
    select dimension_value as version, sum(downloads) as total
    from client_downloads
    where channel = 'crates' and dimension = 'version'
    group by 1 order by total desc limit 6
)
select
    d.date,
    case when r.version is not null then d.dimension_value else 'other versions' end as version,
    sum(d.downloads) as downloads
from client_downloads d
left join ranked r on r.version = d.dimension_value
where d.channel = 'crates' and d.dimension = 'version'
group by all
order by d.date, version
```

<AreaChart emptySet=pass data={crate_versions} x=date y=downloads series=version type=stacked yFmt=num0k
  title="crates.io downloads by version" subtitle="Daily; crates.io keeps 90 days of per-version history" yAxisTitle="Downloads / day" />

## Other registries

```sql registry_packages
select
    case p.channel
        when 'nuget' then 'NuGet (.NET)'
        when 'conda-forge' then 'conda-forge'
        when 'docker' then 'Docker Hub'
        when 'crates' then 'crates.io (Rust)'
    end as registry,
    p.package,
    p.lifetime,
    -- crates.io (one package) also publishes daily counts; show those, as the table at the top does
    coalesce(c.last_7d, p.last_7d) as last_7d,
    coalesce(c.last_30d, p.last_30d) as last_30d
from ${package_windows} p
left join ${channel_windows} c on c.channel = p.channel
order by lower(registry), p.lifetime desc
```

<p class="text-sm text-base-content-muted">
  These registries publish only a running total per package, so the site records it every night and takes the
  difference between two snapshots, scaled to the length of the window because the nightly run does not start at the
  same hour every day. Their counters update in batches and can stand still for days, so a figure is
  left empty when the counter had not moved on the night its window starts or ends. The table at the top counts every
  install once and leaves out the packages that pull in another one listed here: DuckDB.NET.Data and
  DuckDB.NET.Data.Full on NuGet, duckdb and duckdb-cli on conda-forge. crates.io is listed for its lifetime count; its
  7- and 30-day figures are the daily counts from the table at the top.
</p>

<DataTable data={registry_packages} rows=all compact=true>
  <Column id=registry title="Registry" />
  <Column id=package title="Package" />
  <Column id=lifetime fmt=num0 title="Lifetime" />
  <Column id=last_7d fmt=num0 title="Last 7 days" />
  <Column id=last_30d fmt=num0 title="Last 30 days" />
</DataTable>

## GitHub

```sql github_repo
with s as (
    select date, metric, value as stat, max(date) over () as latest_night
    from client_snapshots
    where channel = 'github' and item is null and metric in ('stars', 'forks', 'subscribers', 'open_issues')
),
ends as (
    select
        metric,
        max(latest_night) as last_date,
        arg_max(stat, date) as value,
        max(date) filter (where date <= latest_night - interval 30 day) as earlier_date,
        arg_max(stat, date) filter (where date <= latest_night - interval 30 day) as earlier_value
    from s
    group by metric
)
select
    metric,
    value,
    -- when the night 30 days back is missing, one up to three nights earlier stands in and
    -- the change is scaled back to 30 days
    case when earlier_date >= last_date - interval 33 day
        then round((value - earlier_value) * 30 / datediff('day', earlier_date, last_date))
    end as change_30d
from ends
order by case metric when 'stars' then 1 when 'forks' then 2 when 'subscribers' then 3 else 4 end
```

<Grid cols=4 gap="16px">
  {#each github_repo as g}
  {#if g.change_30d != null}
  <BigValue data={[g]} value=value title={githubLabels[g.metric]} fmt=num0
    comparison=change_30d comparisonDelta=false comparisonFmt="+#,##0;-#,##0" comparisonTitle="in the last 30 days" />
  {:else}
  <BigValue data={[g]} value=value title={githubLabels[g.metric]} fmt=num0 />
  {/if}
  {/each}
</Grid>

```sql releases
select item as release, sub_item::date as published
from client_snapshots
where date = (select max(date) from client_snapshots)
  and channel = 'github_releases' and metric = 'release_downloads'
order by published desc
```

```sql release_daily
-- Downloads per day of a release: the change of its lifetime count over the last seven
-- snapshots, divided by the time between those fetches (the nightly run does not start at
-- the same hour every day). Seven, because release binaries are downloaded far less at weekends.
with s as (
    select date, item as release, value, fetched_at
    from client_snapshots
    where channel = 'github_releases' and metric = 'release_downloads'
),
deltas as (
    select
        date,
        release,
        value - lag(value) over (partition by release order by date) as downloads,
        (epoch(fetched_at) - epoch(lag(fetched_at) over (partition by release order by date))) / 86400 as days
    from s
),
recent as (
    select release from ${releases} order by published desc limit 6
)
select
    d.date,
    d.release,
    sum(d.downloads) over (partition by d.release order by d.date rows between 6 preceding and current row)
        / sum(d.days) over (partition by d.release order by d.date rows between 6 preceding and current row) as downloads_per_day
from deltas d
join recent using (release)
where d.downloads is not null
order by d.date, d.release
```

```sql release_platforms
-- derive the platform from the asset file name, e.g. duckdb_cli-linux-amd64.zip
with assets as (
    select item as release, sub_item as asset, value as downloads
    from client_snapshots
    where date = (select max(date) from client_snapshots)
      and channel = 'github_releases' and metric = 'asset_downloads'
),
recent as (
    select release from ${releases} order by published desc limit 8
)
select
    a.release,
    case
        when a.asset ilike '%linux%' then 'Linux'
        when a.asset ilike '%osx%' or a.asset ilike '%macos%' then 'macOS'
        when a.asset ilike '%windows%' then 'Windows'
        when a.asset ilike '%wasm%' then 'WebAssembly'
        when a.asset ilike '%android%' then 'Android'
        else 'Other'
    end as platform,
    sum(a.downloads) as downloads
from assets a
join recent using (release)
group by all
order by a.release, platform
```

<Grid cols=2 gap="20px">
  <LineChart emptySet=pass data={release_daily} x=date y=downloads_per_day series=release yFmt=num0
    title="Release downloads per day" subtitle="7-day average, six most recent releases" yAxisTitle="Downloads / day" />
  <BarChart emptySet=pass data={release_platforms} x=release y=downloads series=platform swapXY=true type=stacked100 yFmt=pct0
    title="Release downloads by platform" subtitle="Share of downloads, eight most recent releases" />
</Grid>
