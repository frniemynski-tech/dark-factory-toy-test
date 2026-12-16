# Exposure — Stage 2: ecosystems and the dashboard

The stage-1 requirements continue to apply, with the changes below. Numbered section
references such as §3 and §9 refer to `stage-1.md`.

This stage has six parts. Packages now come from several ecosystems, each with its own way
of writing and ordering versions. Upgrades of one package to one version share a slot. The
feed can yank a release, and a deployment can be frozen. The service can take over the state
of a stage-1 service. And operations gets a dashboard in the browser.

## Ecosystems

Every package belongs to an **ecosystem**: `plain`, `wren`, `heron` or `crane`. A package is
its ecosystem and its name together: `libz` in `wren` and `libz` in `crane` are two packages,
each with its own releases and advisories. A deployment may run both.

A release, an advisory and each entry of a scan's `packages` may carry `"ecosystem"`. Without
it, the package is in `plain`. Any other value is `422 validation_failed`. Wherever §1-§14
speak of a package, they mean a package in its ecosystem.

Every record that names a package carries its ecosystem beside it:

```json
{"release": {"ecosystem": "heron", "package": "libz", "version": "2.0", "day": 0}}
{"advisory": {"advisory_id": "A1", "ecosystem": "heron", "package": "libz", ...}}
{"deployment": {..., "packages": [{"ecosystem": "heron", "package": "libz", "version": "1.9"}]}}
{"deployment_id": "d1", "advisory_id": "A1", "ecosystem": "heron", "package": "libz", ...}
{"plan": {..., "upgrades": [{"deployment_id": "d1", "ecosystem": "heron", "package": "libz",
                             "version": "2.0"}]}}
```

A deployment's `packages` are in order of ecosystem name, then package name, each compared
as a string (§3).

`GET /exposures` takes one more optional query parameter, `ecosystem`: only the exposures of
packages in that ecosystem. Any other value is `422 validation_failed`.

## Versions

Each ecosystem has its own version text and its own order, below. Where a version is
expected (a release, a range, a scan), text that is not a version of the package's
ecosystem, or is longer than 64 characters, is `422 validation_failed`. A range's bounds are
in its advisory's ecosystem.

Two versions are **the same version** when neither is older than the other, even when they
are written differently. Every rule that compares versions uses this order, and every rule
about a released version means the same version, not the same text.

Records keep a version as the request that gave it wrote it: a release as released, ranges
as published, a deployment's `packages` and an exposure's `version` as the latest scan wrote
them, and an upgrade as the plan wrote it.

Below, a **number** is a non-negative integer written in decimal with at most 9 digits and no
leading zero (`0` itself is allowed). Strings compare character by character as in §3.

### plain

As §3: `MAJOR.MINOR.PATCH`, three numbers separated by dots, compared component by
component.

### wren

`MAJOR.MINOR.PATCH`, optionally followed by `-` and a pre-release, optionally followed by `+`
and build metadata: `1.4.0`, `1.4.0-rc.2`, `1.4.0+exp.7`, `1.4.0-rc.2+exp.7`.

- `MAJOR`, `MINOR` and `PATCH` are numbers.
- A pre-release and build metadata are each one or more identifiers separated by dots. An
  identifier is one or more of the characters `0-9`, `A-Z`, `a-z` and `-`.
- A pre-release identifier made only of digits is numeric and must be a number. Any other
  identifier is alphanumeric.

Two `wren` versions compare by these rules, in order:

1. `MAJOR.MINOR.PATCH`, as in `plain`.
2. A version without a pre-release is newer than one with a pre-release.
3. Two pre-releases compare identifier by identifier from the left, at the first pair that
   differs: two numeric identifiers as numbers, two alphanumeric identifiers as strings, and
   a numeric identifier is newer than an alphanumeric one. A pre-release whose identifiers
   are all equal to the first identifiers of a longer one is older than it.
4. Build metadata is ignored.

### heron

An optional epoch and `!`, then a release, then at most one suffix: `2.0`, `1.4.2`, `1!0.3`,
`2.0rc1`, `2.0.post3`, `3.1.dev0`.

- The epoch is a number. A version without one has epoch 0.
- The release is one to five numbers separated by dots.
- The suffix is one of `a`, `b` or `rc` followed by a number, or `.post` or `.dev` followed
  by a number. Nothing else may follow the release.

Two `heron` versions compare by these rules, in order:

1. The epoch, as a number.
2. The release, component by component as numbers, the shorter one taken as followed by
   zeros.
3. The suffix: `.dev` is older than `a`, which is older than `b`, then `rc`, then no suffix,
   then `.post`.
4. Two suffixes of the same kind, by their number.

### crane

An optional epoch and `:`, then an upstream part, then optionally `-` and a revision:
`1.2`, `1.2-3`, `2:0.9~rc1-1`, `1.10+dfsg.1`.

- The epoch is a number. A version without one has epoch 0.
- The upstream part starts with a digit. The upstream part and the revision are each one or
  more of the characters `0-9`, `A-Z`, `a-z`, `.`, `+` and `~`. A run of digits in either is
  at most 9 digits long and may have leading zeros.
- A version without a revision has revision `0`.

Two `crane` versions compare by the epoch, as a number, then the upstream parts, then the
revisions. Two parts compare by splitting each, from the left, into alternating runs: a run
of characters that are not digits (perhaps empty), then a run of digits (perhaps empty), and
so on to the end. Runs compare in turn, at the first pair that differs:

- Two digit runs compare as numbers; an empty run is 0.
- Two non-digit runs compare character by character. In this order, `~` is older than the
  end of a run, which is older than any letter; letters are older than `.`, which is older
  than `+`. Letters compare as strings.

## Plans

In a plan, the upgrades of one `wren`, `heron` or `crane` package to the same version take
one slot together, on however many deployments. Each upgrade of a `plain` package takes a
slot of its own. Rules 3 and 4 of §1 count slots, not upgrades:

3. … A plan's upgrades take at most `slots` slots, with at most one upgrade per deployment
   and package.
4. A plan's upgrades take fewer than `slots` slots only when no further upgrade allowed by 3
   would close an open exposure.

Upgrades of `heron libz` to `2.0` on `d1`, `d2` and `d3` take one slot; an upgrade of
`heron libz` to `2.1` on `d4` takes a second, and one of `crane libz` to `2.0` a third.

## Yanked releases

```
POST /yanks      feed
{"ecosystem": "heron", "package": "libz", "version": "2.0.0", "day": 9}
→ 200 {"yank": {"ecosystem": "heron", "package": "libz", "version": "2.0", "day": 9}}
```

The feed yanks a release that should no longer be installed. `ecosystem` is optional, as
for a release; `version` names a released version, and the answer names that release as it
was released. A version that has not been released is `409 unknown_release`; a release
already yanked is `409 already_yanked`. A yank takes an `Idempotency-Key` as in §12.

From the yank on, no plan upgrades to the yanked release: rule 3 of §1 allows only released
versions that are not yanked. A scan may still report a yanked release.

## Freezes

```
POST /freezes      team (own deployments), ops
{"deployment_id": "d1", "from": 12, "until": 15, "day": 10}
→ 201 {"freeze": {"deployment_id": "d1", "from": 12, "until": 15, "day": 10}}
```

`from` is a day, at least `day`; `until` is a day, at least `from`. An unknown deployment, or
another team's to a team, is `404 not_found`. A freeze takes an `Idempotency-Key` as in §12.

A deployment is frozen on every day from `from` to `until` of each of its freezes. On a day
it is frozen, a plan has no upgrade of it, whatever its windows (rule 3 of §1).

## Upgrades

`POST /_test/import` also accepts a document exported by the stage-1 service. Every package
in it is in `plain`, and the quarter continues from where the export left it. A response
completed before the export is repeated exactly as it was.

## Dashboard

`GET /dashboard` serves a page for the operations team and needs no token. It is served by
the service itself and loads nothing from any other host. Server-side and client-side rendering are both
permitted.

The page must expose the `data-testid` attributes below. Additional elements are permitted
and the visual design is the team's choice.

| `data-testid` | Element |
|---|---|
| `dashboard-token` | Text input for the ops token |
| `dashboard-open` | Button. Reads the fleet with the token in `dashboard-token` and shows it |
| `dashboard-refresh` | Button. Reads the fleet again, keeping the token and the ecosystem filter |
| `dashboard-error` | Visible, with a message, when the token is not the ops token. No part of the fleet is shown with it. Absent or hidden otherwise |
| `summary-day`, `summary-open-exposures`, `summary-overdue`, `summary-exploited-open`, `summary-risk` | The five fields of `GET /summary`, each as a plain decimal integer |
| `exposures-ecosystem` | `select` with five options, whose values are the empty string (every ecosystem) and the four ecosystems. Choosing one shows the matching exposures |
| `exposures` | Container. Its children are the exposure rows: the first 50 exposures of `GET /exposures` in the chosen ecosystem, in that order |
| `exposure-{deployment_id}/{advisory_id}` | One exposure's row |
| `exposure-{deployment_id}/{advisory_id}-package` | The ecosystem and the package, as `heron libz` |
| `exposure-{deployment_id}/{advisory_id}-version` | The exposure's `version` |
| `exposure-{deployment_id}/{advisory_id}-due` | The exposure's `fix_by`, as a plain decimal integer |
| `exposure-{deployment_id}/{advisory_id}-state` | `exploited` when the exposure is exploited, else `overdue` when it is overdue, else `open` |

Before `dashboard-open` succeeds, no `summary-*` or `exposure-*` element is visible.

## A starting policy

The policy of §14 applies, with every package in its ecosystem, every version compared in
that ecosystem's order, slots counted as in "Plans", no deployment frozen on the plan's day
and no yanked release. The version an upgrade moves to is the oldest that closes the
exposure and leaves the plan's upgrades taking at most `slots` slots; an exposure that no such version closes is passed over, and the walk goes on to the
end of the list. The upgrade it adds names the release as it was released.
