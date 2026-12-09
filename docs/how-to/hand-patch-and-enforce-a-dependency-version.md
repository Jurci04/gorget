# How-to: hand-patch a vendored dependency, and stop it from regressing

You found a CVE (or other bug) fixed in a newer release of something your
package vendors, and need to do two separate things: ship the fix *now*, and
make sure a later automated update can't silently undo it. `transform:
vendor-bump` does the first; `policy: vendor-constraints` does the second.
They're easy to conflate since both take a package name and a version, but
they run at different times for different reasons.

## The two parts

| | `transform: vendor-bump` | `policy: vendor-constraints` |
|---|---|---|
| Runs | Once, before the `vendor` step re-vendors | Every run, after everything's fetched |
| Does | Edits the dependency manifest/lockfile (`go.mod`, `package.json`, `Cargo.toml`) to require at least the given version -- for a **nested transitive** dependency it uses the ecosystem's override mechanism (npm `overrides`, pnpm `pnpm-workspace.yaml` overrides, yarn `resolutions`, cargo `--precise`) to update transitive copies; incompatible Cargo requirements can prevent an update | Reads back the *actually vendored* version and compares it against the declared minimum |
| Answers | "Bump this dependency before vendoring" | "Did the bump actually take, and does it still hold on every future run?" |

`vendor-bump` alone fixes this release. Nothing stops a later upstream update
from reverting the pin's edit (a fresh `go.mod`/`package.json` from upstream
won't have your hand-added minimum) and silently re-vendoring the vulnerable
version. `vendor-constraints` is what catches that: it doesn't care how the
vendored version got there, it just fails closed if it's ever below the
minimum again.

## 1. Bump it now

```yaml
transform:
  - type: vendor-bump
    ecosystem: go
    pins:
      - dependency: "golang.org/x/net"
        version: "0.23.0"     # >= 0.23.0
  - type: vendor
    ecosystem: go
```

The `version` field supports two constraint modes:

- **Plain version** (e.g. `"0.23.0"`): minimum, meaning `>=0.23.0`, with no
  upper bound (may float across a major version to the latest match)
- **Tilde** (e.g. `"~4.18.2"`): npm-style -- a minimum floor *and* a
  same-series cap, meaning `>=4.18.2` but staying within `4.18.x`. Use this for
  a CVE fix that must not cross a major/minor boundary; note that an unpatched
  `4.18.0` does **not** satisfy `~4.18.2` (so the bump still fires)

```yaml
pins:
  - dependency: "golang.org/x/text"
    version: "0.39.0"    # >= 0.39.0 (no upper bound)
  - dependency: "fast-uri"   # a nested transitive dep -> forced via resolutions
    version: "~3.1.5"    # >= 3.1.5, capped to 3.1.x
```

`vendor-bump` must come before the `vendor` step, and both belong in
`transform:`. This ordering lets the pin's edit land before vendoring reads it.
See [`go-pipeline-demo`](../../examples/go-pipeline-demo/) for this running
against a real `go.mod`.

### Keep pins in a dependency file

A package with several modules (or ecosystems) can declare its pins in a
separate file instead of inline, so one file holds every floor a CVE update
needs to edit:

```yaml
transform:
  - type: vendor-bump
    ecosystem: go
    deps: example.dependencies.yaml

  - type: vendor-bump
    ecosystem: go
    modules:
      - path: examples/remote_storage
    deps: example.dependencies.yaml
```

```yaml
go:
  - dependency: golang.org/x/net
    version: 0.23.0
  - dependency: golang.org/x/text
    version: 0.39.0
    module: examples/remote_storage
pnpm:
  - dependency: follow-redirects
    version: 1.16.2
    module: web/ui/react-app
```

`deps` is resolved next to the pipeline file. The step's `ecosystem` selects the
top-level section, and each entry applies to the step whose single module
matches its optional `module` key (default `.`). A step accepts `pins` or
`deps`, not both; an empty section is a valid no-op.

Native Go bumps update `go.mod` and `go.sum` in the source workspace. Gorget
repacks Source0 after the transform stage, so the build tree receives those edits
without a separate spec patch. It applies all pending Go pins before one tidy
and checks each module with `GOWORK=off`.

Yarn bumps use package-wide resolutions and remove conflicting narrower
selectors. If the project declares `yarnPath`, Node invokes that checked-in
release. A later Yarn vendor step copies the generated lockfile and offline-cache
settings into Source0. Generated caches remain in the vendor archive.

For npm, pnpm and Yarn Berry projects with parallel dependency majors, qualify the target
with an npm version range to update only matching resolved copies:

```yaml
transform:
  - type: vendor-bump
    ecosystem: yarn
    pins:
      - dependency: joi@^17
        version: "~17.13.9"
      - dependency: joi@^18
        version: "~18.3.1"
```

Scoped names work too, for example `@scope/package@^2`. Gorget scopes the ecosystem’s overrides to matching copies, preserves unrelated
branches, and validates the result. Yarn expands matching lockfile descriptors
and existing resolutions. An absent branch stays absent.

When a forced child-major update conflicts with a registry parent's dependency
requirement in Yarn Berry, Gorget queries that parent's latest same-major release using
`yarn npm info`, honoring Yarn's registry and authentication settings. It adds
the parent update only if that release accepts every requested child update;
otherwise it fails rather than crossing the parent's major. Same-major child
updates continue to use the explicit override without a parent metadata query.

Minimum-version checks include older transitive copies. A newer copy does not
make a vulnerable older copy acceptable. Cargo can reject a requested update if
transitive requirements conflict with it. Review application compatibility when
a package-wide constraint crosses a dependency major version.

pnpm bumps use the project's exact `packageManager` declaration and share CLI
setup with offline vendoring. When upstream omits that declaration, set
`package-manager-version` on the bump to an exact fallback version; Gorget
records it in Source0 and preserves any upstream declaration. For a module that
only needs offline caching, set `package-manager-version` on the vendor step
instead: it selects the same pnpm CLI without editing `package.json`, keeping a
frozen lockfile valid.

Cargo bumps update registry requirements across the workspace root and declared
members before resolving `Cargo.lock`. Inline-table features, renamed crates and
workspace inheritance are preserved. Select the workspace root as the module path.
Use a tilde target to keep the fix within a compatible release series.

Maven bumps update a dependency's locally defined version property when present,
keeping references to that property aligned across dependencies and plugins.

When a package uses `go-vendor-tools.toml` dependency overrides, it can instead
synchronize the generated module metadata into `Source0` itself:

```yaml
fetch:
  - type: git
    repo: "${UPSTREAM_REPO}"
    ref: "v${VERSION}"
transform:
  - type: vendor
    ecosystem: go
    sync-go-modules: true
```

Gorget vendors an isolated copy of the source tree, copies only `go.mod`,
`go.sum`, `go.work`, and `go.work.sum` back to Source0, and deterministically
repacks Source0. It deliberately does not copy the generated `vendor/` tree;
that remains Source1. `sync-go-modules` is transform-only because it needs the
transform stage's source-artifact repack step.

## 2. Enforce it forever

```yaml
policy:
  vendor-constraints:
    - package: golang.org/x/net
      ecosystem: go
      version: "0.23.0"
      reason: "CVE-2024-XXXXX"
```

This is a completely independent check -- it re-resolves the actually
vendored version (`go list -m`, a JavaScript lockfile, `Cargo.lock`, or Maven's
dependency tree, depending on `ecosystem`) on every single run and compares it
against `version`, regardless of whether that version got there via your
`vendor-bump` step, a manually-edited lockfile, or upstream just happening to
require it already. See
[Add a policy check to an existing pipeline](add-a-policy-check.md) for more
on this section, and
[`policy-demo`](../../examples/policy-demo/) for a runnable simulation of the
regression this is designed to catch.

### Enforce the floors from the same file

If `vendor-bump` uses `deps`, point the policy at that file too:

```yaml
policy:
  vendor-constraints:
    deps: example.dependencies.yaml
```

Each entry is checked against its ecosystem and `module` (default `.`).
Entries are checked on the vendored output when a `vendor` step covers the
module; otherwise the floor is checked on the source tree the `vendor-bump`
step produced, so a module that is bumped but never vendored (a standalone
example, or a JavaScript app with a prebuilt offline cache) is still enforced.
The policy fails if the file contains no floors or if an entry has neither.
Add an optional `reason` to a dependency entry for diagnostics, such as a CVE
ID. The policy can use `deps` without a bump step.

For JavaScript entries such as `foo@^1`, the floor applies to every resolved
copy in that range. If the range is no longer present, the check passes.

## Do you need both?

- **Fixing a CVE and want it to stick**: both. `vendor-bump` does the bump,
  `vendor-constraints` makes sure it can't quietly disappear later.
- **Someone already hand-edited the lockfile in a previous commit**: just
  `vendor-constraints` -- there's nothing left to bump, only to keep
  enforced.
- **A one-time bump you're confident upstream will carry forward on its
  own** (e.g. bumping to match a new upstream release that already requires
  the fixed version): `vendor-bump` alone is enough; add
  `vendor-constraints` later if you ever see it regress.

## Test locally

```bash
gorget --version <current-version> \
  --package-dir /path/to/your/package \
  --pipeline-file /path/to/your/package/pipeline.yaml \
  --output-dir /tmp/gorget-output
```

Run without `--dry-run` to execute updates and policy checks. A dry run only
plans the pipeline.

Check `report.json`'s `transform` stage for the pin taking effect, and
`policy` stage's `vendor-constraints` check for a `"status": "passed"`
entry. See the README's [Exit codes](../../README.md#exit-codes) table --
a regression here is a policy violation, exit `2`.
