# CallPilot v4.0 macOS release kit

Run the examples from the repository root. The standalone packager takes an existing macOS application. The workflow also builds an app from a Swift package.

## Package a local app

Use macOS and its built-in Bash, `ditto`, `hdiutil`, `shasum` and standard file utilities. No package manager is required. The input must be a `.app` directory with `Contents/Info.plist`. Finish signing and any app notarization before packaging. The script preserves the supplied bundle contents.

```bash
kit=callpilot-release-kit
app="build/CallPilot.app"
"$kit/build_dmg.sh" --app "$app" --version 4.0 --out-dir dist --dry-run
"$kit/build_dmg.sh" --app "$app" --version 4.0 --out-dir dist
(cd dist && shasum -a 256 -c CallPilot-v4.0.dmg.sha256)
hdiutil verify dist/CallPilot-v4.0.dmg
```

- Use a version such as `4.0`, `4.0.1` or `4.0.1-rc.1`. The builder adds the `v` prefix. Optional build metadata such as `+ci.5` stays in the filename.
- The mounted volume defaults to `CallPilot`. Use `--out-dir "release files" --volume-name "CallPilot Installer 4"` to customize the destination and Finder label. The DMG and checksum filenames stay the same.
- Dry runs check the inputs and print the plan without writing files. Use an output directory outside the app. Either existing output, including a dangling symlink, stops the build.
- The compressed UDZO image contains `CallPilot.app` and `Applications -> /Applications`. The adjacent `.dmg.sha256` file uses the DMG basename, so both files can move together.
- The builder stages files privately under the output directory. An exit trap removes that staging directory on completion, failure or handled interruption. If the macOS sandbox explicitly blocks `hdiejectd`, the builder uses `hdiutil makehybrid` and `hdiutil convert` to produce the same HFS+ layout and UDZO compression without mounting.

## Enable tag releases

GitHub discovers workflows under `.github/workflows/`. Keep the kit in the repository and copy the template into that directory in the CallPilot source repository. Review and commit the workflow before tagging. Keep the installed workflow in sync with this template.

```bash
mkdir -p .github/workflows
cp callpilot-release-kit/release.yml .github/workflows/release.yml
```

The workflow expects `app/Package.swift` with an executable product named `CallPilot`, support for both arm64 and x86_64, and access to the `macos-14` runner. It runs `swift build -c release -Xswiftc -warnings-as-errors` from `app/` with both architectures selected. Adapt the assembly step for additional frameworks, entitlements, icons or an existing app target. Check the sample bundle identifier `com.callpilot.CallPilot` and privacy descriptions against the app.

**Signing** — The template applies an ad hoc signature. Gatekeeper can block downloaded builds. For Developer ID distribution, replace the signing step with your signing and notarization process, staple the app before packaging and update the release notes. A SHA-256 match checks file integrity only.

1. Protect the release tags and allow the publish job to write repository contents. GitHub supplies the job token. The build job has read-only repository access.
2. Push a reviewed tag such as `v4.0`. The `v*` workflow runs unittest discovery for `tests/test_callpilot_*.py`, pytest for `tests/v3/` with `PYTHONPATH=engine`, and the release kit tests. It builds a universal Swift executable, copies SwiftPM resource bundles and signs the app. It verifies the checksum, mounts the final image read-only, checks the Applications link and verifies the packaged signature.
3. The publish job downloads the two assets and checks the digest again before creating a GitHub Release. The notes include installation, verification, the digest and GitHub's generated changes. A tag such as `v4.0.1-rc.1` creates a prerelease. Use a new version for a changed public build.

## Update a Homebrew tap

`callpilot.rb` targets `github.com/callpilot/callpilot`. Change the URL and homepage for a fork. Download both assets from the same release into `dist/`, verify the checksum, then render the template into your tap's `Casks/` directory. Set `tap` to your existing tap checkout.

```bash
set -e
version=4.0
tap="/path/to/homebrew-tap"
image="CallPilot-v$version.dmg"
(cd dist && shasum -a 256 -c "$image.sha256")
digest=$(shasum -a 256 "dist/$image" | cut -d ' ' -f 1)
sed -e "s/{{VERSION}}/$version/g" -e "s/{{SHA256}}/$digest/g" \
  callpilot-release-kit/callpilot.rb > "$tap/Casks/callpilot.rb"
ruby -c "$tap/Casks/callpilot.rb"
```

Review the rendered Cask and test it in the tap before publishing. The placeholder template alone cannot install a release.

## Run the tests

Use macOS with Python 3.10+, pytest, PyYAML, Ruby and Apple's command-line developer tools. In a Python environment with the dependencies installed, run the following command.

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -p no:cacheprovider -q callpilot-release-kit/test_release_kit.py
```

The integration test creates a disposable app, builds and checks a real image, and attempts a read-only mount under pytest's temporary directory. It detaches in a `finally` block. Only the specific local `hdiejectd` sandbox denial enables offline inspection with `7z`, which checks the HFS+ entries, executable mode, plist and symlink targets. GitHub Actions requires a successful mount. The publication tests capture GitHub CLI arguments locally without contacting GitHub.
