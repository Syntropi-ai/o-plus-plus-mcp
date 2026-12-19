# Releasing the O++ clients and the `opp` command line

One tag, `vX.Y.Z`, releases three packages at the same version:

| Registry | Package | Built from | What it gives you |
| --- | --- | --- | --- |
| PyPI | `opp-client` | `client/python` | `import opp_client` |
| PyPI | `opp-cli` | `cli` | the `opp` command; it pins `opp-client` at the same version |
| npm | `opp-client` | `client/ts` | `import { ... } from "opp-client"` |

[`.github/workflows/release.yml`](.github/workflows/release.yml) publishes them
with trusted publishing: each publish job proves it is this workflow, in this
repository and GitHub environment, with a short-lived GitHub OIDC token. No
PyPI or npm token exists anywhere, so there is no secret to store, rotate or
leak. Versions are 0.x: a breaking change bumps the minor version.

## What the workflow does

When a tag matching `vX.Y.Z` is pushed:

1. It runs the CLI and generated-client checks (`cli.yml` and
   `client-generated.yml`, called as reusable workflows).
2. It stops unless the tag is on `main` and every version owner (below) equals
   the tag.
3. It fetches Production's anonymous `tools/list` and stops if the tagged
   generated client differs from it. The fetched file is kept as the run's
   `production-tools-list` artifact. Nothing is published.
4. It builds the wheels, the sdists and the npm tarball, installs them in a
   clean environment and runs `opp --version`.
5. It publishes `opp-client` to PyPI, then `opp-cli`, and `opp-client` to npm
   with provenance.
6. On a clean runner it installs `opp-cli` from PyPI and `opp-client` from npm,
   then creates the GitHub release. The release notes are the tag's message.

## First release: one-time setup

Steps 3 to 5 belong in one sitting. A PyPI pending publisher doesn't reserve its
project name, and an npm trusted publisher expires unless its first publish
succeeds within 2 days.

Never create a PyPI API token or an npm access token, and never add a secret to
the environments: nothing here needs one.

### 1. Check `main`

- `main` contains `.github/workflows/release.yml`, and both `cli.yml` and
  `client-generated.yml` list `workflow_call:` (the release calls them).
- The committed snapshot may no longer match Production. That's safe: the run
  stops at step 3 of the workflow before publishing anything. See
  [When a run fails](#when-a-run-fails).

### 2. Create the registry accounts

Use a Syntropi-owned address, preferably a shared one that outlives any one
person, and turn on two-factor authentication on both. Save the recovery codes
where the team keeps account recovery codes.

- **PyPI:** register at <https://pypi.org/account/register/>, verify the email,
  then add two-factor authentication under **Account settings**.
- **npm:** sign up at <https://www.npmjs.com/signup>, verify the email, then
  turn on two-factor authentication under **Account → Two-Factor
  Authentication**.

### 3. Create the GitHub environments (repository admin)

In **Settings → Environments → New environment**, create three environments
with exactly these lowercase names: `pypi-opp-client`, `pypi-opp-cli` and `npm`.
For each one, under **Deployment branches and tags**, choose **Selected branches
and tags**, then **Add deployment branch or tag rule** with **Ref type: Tag** and
**Name pattern: `v*`**. Add no secrets and no variables.

Or with the GitHub CLI, as a repository admin:

```sh
for env in pypi-opp-client pypi-opp-cli npm; do
  gh api -X PUT "repos/Syntropi-ai/o-plus-plus-mcp/environments/$env" \
    -F 'deployment_branch_policy[protected_branches]=false' \
    -F 'deployment_branch_policy[custom_branch_policies]=true'
  gh api -X POST "repos/Syntropi-ai/o-plus-plus-mcp/environments/$env/deployment-branch-policies" \
    -f name='v*' -f type=tag
done
```

Optional, but these are what decide who can publish. The rule above only checks
that a run started from a `v*` tag, so whoever can push a `v*` tag can publish
all three packages, and by default that is everyone with write access to the
repository. Add one or both:

- **Required reviewers** on the three environments, so a second person
  approves each publish. Without them, pushing the tag is the approval.
- A **tag ruleset** on `v*` (**Settings → Rules → Rulesets → New tag
  ruleset**) that lets only admins create, update or delete release tags, if
  the organization's plan offers it.

### 4. PyPI: add two pending publishers

Signed in to PyPI, open **Your account → Publishing**
(<https://pypi.org/manage/account/publishing/>). Under **Add a new pending
publisher**, choose **GitHub** and add each row:

| PyPI Project Name | Owner | Repository name | Workflow name | Environment name |
| --- | --- | --- | --- | --- |
| `opp-client` | `Syntropi-ai` | `o-plus-plus-mcp` | `release.yml` | `pypi-opp-client` |
| `opp-cli` | `Syntropi-ai` | `o-plus-plus-mcp` | `release.yml` | `pypi-opp-cli` |

The environments must differ: PyPI refuses a second pending publisher with the
same owner, repository, workflow and environment. Each pending publisher creates
its project on the first publish and then stays as the project's publisher.

### 5. npm: create the package name and its trusted publisher

npm adds a trusted publisher only to a package that already exists, so create
the name with an empty placeholder version. On your own machine, with npm
11.15.0 or later (`npm --version`; update with `npm install -g npm@11`):

```sh
npm login
mkdir opp-client-placeholder && cd opp-client-placeholder
cat > package.json <<'EOF'
{
  "name": "opp-client",
  "version": "0.0.0",
  "description": "Placeholder that sets up trusted publishing; install 0.1.0 or later.",
  "license": "Apache-2.0",
  "repository": { "type": "git", "url": "git+https://github.com/Syntropi-ai/o-plus-plus-mcp.git" }
}
EOF
npm publish --access public
npm trust github opp-client --repo Syntropi-ai/o-plus-plus-mcp --file release.yml --env npm --allow-publish
```

`npm publish` asks for your second factor, and `npm trust` needs two-factor
authentication turned on for the account. Instead of `npm trust`,
you can use the package's **Settings → Trusted publishing** on npmjs.com:
choose **GitHub Actions**, with **Organization or user** `Syntropi-ai`,
**Repository** `o-plus-plus-mcp`, **Workflow filename** `release.yml`,
**Environment name** `npm`, and allow `npm publish`.

Then, in the package's **Settings → Publishing access**, choose **Require
two-factor authentication and disallow tokens** and save. Trusted publishing
still works; tokens no longer can.

Finally, revoke the session token that `npm login` left on your machine:

```sh
npm logout
```

### 6. Tag the release

Tag the same day, within 2 days of step 5 at most. On an up-to-date `main`:

```sh
git switch main && git pull --ff-only
git tag -a v0.1.0 -F - <<'EOF'
First release of the O++ clients and the opp command line.

- opp-client on PyPI and npm: typed Python and TypeScript clients generated from O++'s tools/list.
- opp-cli on PyPI: the opp command line for agent sign-in, Event wake-ups and setup files.
EOF
git push origin v0.1.0
```

Then follow **Actions → Release**, and see [When a run fails](#when-a-run-fails)
if it doesn't finish.

### 7. After the first release

- Give a second person ownership, so the packages never depend on one account:
  on PyPI, **Manage → Collaborators** on both `opp-client` and `opp-cli`, with
  the role **Owner**.
- On npm, mark the placeholder as replaced and add the same person as an owner,
  then log out again:

  ```sh
  npm login
  npm deprecate opp-client@0.0.0 "Placeholder; install 0.1.0 or later"
  npm owner add <their npm username> opp-client
  npm logout
  ```

## Every later release

1. In one pull request, set the new version in every version owner:
   - `__version__` in `client/python/opp_client/__init__.py`;
   - `__version__` in `cli/opp_cli/__init__.py`;
   - the `opp-client==` pin in `cli/pyproject.toml`;
   - `client/ts/package.json` and `package-lock.json`: run
     `npm version X.Y.Z --no-git-tag-version` in `client/ts`.
2. If O++ has changed its tools since the last release, regenerate the client
   in the same or an earlier pull request (below).
3. Merge, then tag `main` as in step 6 with that release's notes.

## When a run fails

- **The tools/list check failed** ("Production tools/list differs from the
  tagged client"). Nothing was published. Delete the tag
  (`git push --delete origin vX.Y.Z && git tag -d vX.Y.Z`), land a regeneration
  pull request from the run's artifact (below), then tag again.
- **Anything else failed before a publish job ran** (tests, the version check,
  the build): nothing was published. Delete the tag, fix `main`, then tag again.
- **A publish job, or a later one, failed:** use **Re-run failed jobs**. Once
  any package of a version is published, never delete or move its tag: PyPI
  and npm never accept the same version twice. If the code needs a fix, release
  the next patch version.
- **The npm trusted publisher expired** (no successful publish within 2 days
  of creating it): delete it in the package's settings, create it again as in
  step 5, then re-run the failed jobs.

### Regenerating the client

Use the fetched file from the failed run, so the new client matches exactly what
the release compared:

```sh
gh run download <run id> --repo Syntropi-ai/o-plus-plus-mcp --name production-tools-list --dir /tmp/production-tools-list
python3 client/gen/fetch_snapshot.py --from-file /tmp/production-tools-list/tools-list.json
python3 client/gen/generate.py
```

Update the snapshot note in `client/README.md`, run the client and CLI tests,
and open a pull request with the regenerated files.
