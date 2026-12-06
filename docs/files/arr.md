---
hide:
  - tags
tags:
  - radarr_add_missing
  - radarr_add_missing_initial
  - radarr_add_missing_per_week
  - radarr_add_missing_ledger_tag
  - radarr_add_existing
  - radarr_upgrade_existing
  - radarr_monitor_existing
  - radarr_ignore_cache
  - radarr_folder
  - radarr_root_folder_path
  - radarr_monitor
  - radarr_availability
  - radarr_minimum_availability
  - radarr_quality
  - radarr_quality_profile
  - radarr_tag
  - radarr_tags
  - radarr_search
  - item_radarr_tag
  - item_radarr_tag.remove
  - item_radarr_tag.sync
  - sonarr_add_missing
  - sonarr_add_missing_initial
  - sonarr_add_missing_per_week
  - sonarr_add_missing_ledger_tag
  - sonarr_add_existing
  - seerr_add_missing
  - seerr_add_existing
  - seerr_instance
  - seerr_overrides
  - sonarr_upgrade_existing
  - sonarr_monitor_existing
  - sonarr_ignore_cache
  - sonarr_folder
  - sonarr_root_folder_path
  - sonarr_monitor
  - sonarr_quality
  - sonarr_quality_profile
  - sonarr_language
  - sonarr_language_profile
  - sonarr_series
  - sonarr_series_type
  - sonarr_season
  - sonarr_season_folder
  - sonarr_tag
  - sonarr_tags
  - sonarr_search
  - sonarr_cutoff_search
  - item_sonarr_tag
  - item_sonarr_tag.remove
  - item_sonarr_tag.sync
---

# Radarr, Sonarr, and Seerr Options

Control media additions, requests, and tag updates for an individual collection
or playlist definition. Put these options beside a builder, rather than inside
its dictionary. For source selection, see the
[Radarr](builders/radarr/index.md) and [Sonarr](builders/sonarr/index.md) builders.

!!! warning "Configure the service first"

    Configure [Radarr](../config/radarr.md), [Sonarr](../config/sonarr.md), or
    [Seerr](../config/seerr.md) globally or for the library before using its
    definition options. Radarr/Sonarr values inherit their global/library
    configuration unless overridden here.

    A `radarr_*` or `sonarr_*` definition option on a library where that service
    is not configured is ignored with an info log line, and the collection is
    still built. The Radarr and Sonarr builders still need the service.

## Adding to arr

| Option | Selects for addition |
|:-------|:---------------------|
| `radarr_add_missing`, `sonarr_add_missing` | Builder results missing from Plex |
| `radarr_add_existing`, `sonarr_add_existing` | Builder results already in Plex but not in Radarr/Sonarr |

<span id="arr-add-missing"></span>
<span id="arr-add-existing"></span>

Missing additions help acquire unavailable media. Existing additions register
media you already have. When Plex and Radarr/Sonarr see different filesystem
paths, set `plex_path` with `radarr_path` or `sonarr_path` in the corresponding
service configuration; those mappings are not definition-level options here.

## Shared Radarr/Sonarr overrides

All options in this table are booleans. Use unquoted `true` or `false` to override
the corresponding service setting for this definition.

| Radarr option | Sonarr option | Purpose |
|:--------------|:--------------|:--------|
| `radarr_add_missing` | `sonarr_add_missing` | Add missing builder results |
| `radarr_add_missing_initial` | `sonarr_add_missing_initial` | Items the collection may add in its first 7 days; use with `*_add_missing_per_week`. See [Add Missing Drip](#add-missing-drip) |
| `radarr_add_missing_per_week` | `sonarr_add_missing_per_week` | Items the collection may add per rolling 7 days after its first week. See [Add Missing Drip](#add-missing-drip) |
| `radarr_add_missing_ledger_tag` | `sonarr_add_missing_ledger_tag` | Tag counted by the drip; on its own it tags every add without limiting. See [Add Missing Drip](#add-missing-drip) |
| `radarr_add_existing` | `sonarr_add_existing` | Add existing Plex media to the service |
| `radarr_upgrade_existing` | `sonarr_upgrade_existing` | Apply the definition's quality profile to existing records |
| `radarr_monitor_existing` | `sonarr_monitor_existing` | Apply monitoring settings to existing records |
| `radarr_ignore_cache` | `sonarr_ignore_cache` | Ignore Kometa's cache when adding items |
| `radarr_search` | `sonarr_search` | Search when adding media |

### Missing movies

Selects the top 20 popular TMDb movies and enables missing-movie additions to
Radarr. `true` is a boolean, while `20` is the builder's integer result count.
The root folder and profile strings must match your Radarr configuration.

```yaml
collections:
  Popular Movies to Add:
    tmdb_popular: 20
    radarr_add_missing: true
    radarr_root_folder_path: /movies
    radarr_quality_profile: HD-1080p
    radarr_search: true
```

## Add Missing Drip

`radarr_add_missing_initial`/`radarr_add_missing_per_week` (and the `sonarr_` equivalents) drip a collection's `add_missing` adds into Radarr/Sonarr, so a list that grows (for example a member-submitted one) cannot flood the library or the download queue. Both must be given together. Without them `add_missing` behaves exactly as before.

* The ledger is a tag in Radarr/Sonarr. Everything a dripped collection adds is tagged with the ledger tag (in addition to any `radarr_tag`/`sonarr_tag`). It defaults to `kl-` plus the collection name in lowercase with runs of other characters turned into `-`, so renaming a collection starts a new ledger unless you pin `radarr_add_missing_ledger_tag`/`sonarr_add_missing_ledger_tag`.
* Nothing is stored by Kometa: each run reads the `added` date of every item carrying the ledger tag in Radarr/Sonarr.
    * **First week:** while no item carries the tag yet, or the oldest one was added less than 7 days ago, the collection may add up to `initial` items in total.
    * **After that:** it may add up to `per_week` items per rolling 7 days, minus the tagged items added in the last 7 days.
    * Every tagged item counts, including ones that are no longer on the list (they were still downloads). An item with no `added` date counts as added now (it uses up the allowance), so a missing date never grants extra adds.
* Missing items are added in list order. Items already in Radarr/Sonarr, or already in Kometa's add cache, are passed through and do not use the allowance.
* Items that carry the ledger tag but are no longer on the list are **orphans**. Kometa never deletes anything or removes tags in Radarr/Sonarr; orphans are only logged and written to the missing report.
* **Fail closed:** if any builder for the collection fails or returns nothing, or any list entry cannot be resolved, Kometa cannot trust that it sees the whole list, so it adds nothing for that collection that run. The reason is logged, and everything that would have been added is reported as held back.
* Items held back by the drip are logged (the next run continues where this one stopped), written to the missing report under `Held Back by Add Missing Drip`, and included in the collection changes webhook as `radarr_held_back`/`sonarr_held_back`.
* **Exempt lists:** setting only `radarr_add_missing_ledger_tag`/`sonarr_add_missing_ledger_tag` tags every add without limiting anything.
* To bring items that were added before the drip existed under it, give them the ledger tag in Radarr/Sonarr.

```yaml
collections:
  Member Picks:
    letterboxd_list: https://letterboxd.com/someone/list/picks/
    radarr_add_missing: true
    radarr_add_missing_initial: 50
    radarr_add_missing_per_week: 10
  Staff Picks:
    letterboxd_list: https://letterboxd.com/someone/list/staff/
    radarr_add_missing: true
    radarr_add_missing_ledger_tag: kl-staff-picks   # exempt: tagged, not limited
```

## Radarr options {#radarr-definition-settings}

| Attribute | Value | Purpose |
|:----------|:------|:--------|
| `radarr_root_folder_path` | Folder path string | Root folder for additions |
| `radarr_monitor` | Boolean | Monitor newly added movies |
| `radarr_minimum_availability` | `announced`, `cinemas`, `released`, `db` | Override the service's `availability` setting |
| `radarr_quality_profile` | Radarr quality profile | Override `quality_profile` |
| `radarr_tags` | YAML list or comma-separated tag string | Override the service's `tag` setting |

### Radarr add settings

These correspond to the options available when adding a movie in Radarr.

??? info "Radarr add screen"

    ![Radarr add settings](../assets/images/files/radarr-settings.png)

## Sonarr options {#sonarr-definition-settings}

| Attribute | Value | Purpose |
|:----------|:------|:--------|
| `sonarr_root_folder_path` | Folder path string | Root folder for additions |
| `sonarr_monitor` | `all`, `future`, `missing`, `existing`, `pilot`, `first`, `latest`, `none` | Episode monitoring policy |
| `sonarr_quality_profile` | Sonarr quality profile | Override `quality_profile` |
| `sonarr_language_profile` | Sonarr language profile | Override `language_profile` |
| `sonarr_series_type` | `standard`, `daily`, `anime` | Series type for additions |
| `sonarr_season_folder` | Boolean | Use season folders |
| `sonarr_tags` | YAML list or comma-separated tag string | Override the service's `tag` setting |
| `sonarr_cutoff_search` | Boolean | Search for episodes with an unmet quality cutoff |

Use the exact profile names, including spaces and capitalization, from your
service configuration.

### Sonarr add settings

Selects 10 popular shows, enables missing-show additions, monitors future episodes,
and uses season folders. `future` is a monitoring string, not a boolean. Tags are
strings in a YAML list; replace paths and profiles with your own values.

```yaml
collections:
  Popular Shows to Add:
    tmdb_popular: 10
    sonarr_add_missing: true
    sonarr_root_folder_path: /tv
    sonarr_quality_profile: HD-1080p
    sonarr_monitor: future
    sonarr_series_type: standard
    sonarr_season_folder: true
    sonarr_tags:
      - kometa
      - popular
```

??? info "Sonarr add screen"

    ![Sonarr add settings](../assets/images/files/sonarr-settings.png)

## Arr edit settings

These options affect items found by the builders that already have a record in
Radarr/Sonarr. They differ from `radarr_tags` / `sonarr_tags`, which override the
service's addition settings. Values accept a YAML list or comma-separated string.

| Radarr option | Sonarr option | Effect |
|:--------------|:--------------|:-------|
| `item_radarr_tag` | `item_sonarr_tag` | Append the supplied tags |
| `item_radarr_tag.remove` | `item_sonarr_tag.remove` | Remove the supplied tags |
| `item_radarr_tag.sync` | `item_sonarr_tag.sync` | Replace the existing tag set with the supplied tags |

=== "Append"

    Finds library movies tracked by Radarr and appends the `kometa` and
    `reviewed` tags to their Radarr records, retaining other existing tags.

    ```yaml
    collections:
      Tagged Radarr Movies:
        radarr_all: true
        item_radarr_tag:
          - kometa
          - reviewed
    ```

=== "Remove"

    Removes `old-tag` from Sonarr records for the selected series. It does not
    remove the series or its other tags.

    ```yaml
    collections:
      Update Sonarr Tags:
        sonarr_all: true
        item_sonarr_tag.remove: old-tag
    ```

=== "Synchronize"

    Sets selected movies' Radarr tags to exactly `kometa` and `curated`.
    Other existing tags are removed; the quoted value is a comma-separated string.

    ```yaml
    collections:
      Curated Radarr Tags:
        radarr_taglist: curated
        item_radarr_tag.sync: "kometa,curated"
    ```

## Seerr options {#seerr-definition-settings}

Seerr routes movie/show requests through its configured Radarr and Sonarr servers.
Its request options are independent of direct Radarr/Sonarr additions: enabling
both routes also sends additions directly to those services.

| Attribute | Value | Purpose / default |
|:----------|:------|:------------------|
| `seerr_add_missing` | Boolean | Request media missing from Plex |
| `seerr_add_existing` | Boolean | Request media already in Plex, such as a 4K version |
| `seerr_instance` | `standard`, `4k`, `both` | Request tier; default `standard` |
| `seerr_overrides` | Dictionary with `standard` and/or `4k` | Per-tier server, profile, and root-folder overrides |

Each override tier can contain `server_id`, `quality_profile` (ID or name), and
`root_folder`. Unset values use Seerr's defaults for that tier; configure regular
and 4K servers in Seerr. `both` makes separate tier requests, so one tier's failure
or duplicate does not prevent the other from being attempted. Shows request all
seasons. See [Seerr configuration](../config/seerr.md) for connection settings.

=== "Both tiers"

    Requests missing popular movies in both standard and 4K tiers. The integer
    `20` limits the source builder; `true` enables requests and `both` is a tier string.

    ```yaml
    collections:
      Popular Movie Requests:
        tmdb_popular: 20
        seerr_add_missing: true
        seerr_instance: both
    ```

=== "Existing media and nested overrides"

    Requests a 4K version of movies already in Plex. The nested dictionary
    overrides only the 4K tier. Replace server ID, quality profile ID, and root
    folder with values from your Seerr setup.

    ```yaml
    collections:
      Existing Movies in 4K:
        plex_all: true
        seerr_add_existing: true
        seerr_instance: 4k
        seerr_overrides:
          4k:
            server_id: 2
            quality_profile: 4
            root_folder: /media/movies-4k
    ```
