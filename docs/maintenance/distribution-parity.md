# Maintaining both Alarm.com distributions

The official source of record is [pyalarmdotcom/alarmdotcom](https://github.com/pyalarmdotcom/alarmdotcom), default branch `master`. [ibasebcast/ha-alarmdotcom](https://github.com/ibasebcast/ha-alarmdotcom), default branch `main`, remains a supported distribution for existing users. Neither channel requires users to switch repositories.

For each release, integrate and test the same runtime source, tests, bundled card, changelog and version-specific release notes in both repositories. Repository-specific installation instructions, GitHub badges, manifest documentation and issue URLs, and startup issue links differ intentionally. The parity checker validates and normalizes those exact distribution URLs before comparing runtime content. Compare the release candidate trees with:

```sh
python scripts/check_distribution_parity.py /path/to/alarmdotcom /path/to/ha-alarmdotcom
```

Both CI suites must pass before a paired release. Use the same new version in the manifest, bundled library and release notes. Publish the same version tag on each validated default branch. The existing tag-triggered release workflow remains supported. Alternatively, after both candidate PRs pass checks, deliberately set each merge commit's first line to `release: publish vVERSION`; only successful default-branch push tests for such a commit can trigger publication. Normal merges do not publish. Never overwrite an existing release tag. Check both Releases pages and the ZIP package metadata after publication.

Keep the old tags and release notes intact. Address issues in the repository where they were reported; link companion PRs across repositories and close reports only when their specific issue is resolved. Keep legacy v3 history and opt-in experimental builds separate.
