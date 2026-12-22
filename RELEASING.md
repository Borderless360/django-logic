# Releasing Django Logic

A version tag publishes to PyPI and creates the matching GitHub release.
Branch pushes do not publish packages.

1. Start from the latest `master`. Merge each change into `staging` first and validate it there.
   Keep unrelated staged changes out of the release candidate.
   Before adding the changelog entry, run
   `python scripts/release_notes.py --next-version`. Set that version in
   `pyproject.toml` and the README. Use the UTC date when preparing the release.
   For example, the first release on 8 December 2026 is `26.12.8`. A second
   release at 14:00 UTC is `26.12.8.14`, and another that hour is
   `26.12.8.14.1`. A second release during the midnight hour uses `.0.1`
   because Python treats `.0` as equal to the day's first version.
   If another release merges first, run the command against the updated changelog
   before merging yours.
2. Move the changelog's unreleased entries into a dated version section.
   Use full GitHub URLs with the release tag for guide links. Relative links break on GitHub release pages.
   A release that changes an upgrade step also updates the table at the top of `docs/upgrading.md`.
3. Run `python tests/manage.py test`, including metadata consistency checks.
   Run the PostgreSQL checks used by CI as well.
4. A release maintainer runs each consumer's validation against the candidate source,
   including the private `django-logic-test` qualification application's real-worker matrix.
   External contributors run the public repository checks above; the maintainer supplies private qualification evidence.
   Record the exact candidate commit and results. Do not publish while these checks fail.
5. Merge the release changes into `staging` and verify the checks on that commit.
   If `staging` contains only the planned changes, open a pull request from `staging` to `master`.
   Otherwise, create a branch from `master` with only the validated changes and repeat the checks on that candidate.
   Merge the qualified pull request into `master`. Verify the merged tree matches the tested candidate.
   Qualify any additional changes before tagging.
6. Tag the verified merge commit and push that tag:

   ```bash
   version=$(python -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])")
   git tag -a "v$version" <verified-merge-commit> -m "django-logic $version"
   git push origin "v$version"
   ```

   [The publish workflow](.github/workflows/publish.yml) checks the tag against
   the package version, requires the PostgreSQL matrix and dated release notes,
   runs SQLite tests, builds the package, uploads it through
   PyPI trusted publishing, and creates release notes from the changelog.
   Watch the workflow and verify that it succeeds.
7. Install the published version in a clean virtual environment and import it.

Trusted publishing uses the repository's `pypi` environment and `publish.yml`
workflow. It does not require a long-lived PyPI token in the repository.
The workflow skips files and releases that already exist when a tag is rerun.
A published version cannot be replaced with different files.

If the workflow is unavailable, create a temporary token that day and use a new,
empty build directory. Run `uv build --out-dir <directory>`, then
`uvx twine check <directory>/*` and `uvx twine upload <directory>/*` on those same files.
Revoke the token immediately afterward. Never commit publishing credentials.
