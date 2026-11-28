Unless explicitly stated otherwise, assume all python-related prompts and research concern the `nokia-ui` module and its dependencies.

## Package build & delivery
Always source `activate.sh` from the repository root before running `pmbootstrap`:

- **Build**:
  ```sh
  . ./activate.sh && pmbootstrap checksum <package> && pmbootstrap build --arch=armv7 <package>
  ```
  (Pass `--arch=armv7` for target handset builds—omitting it on `noarch` packages like `nokia-ui` attempts to build `x86_64/py3-slint` and fails. Add `--force` when rebuilding without bumping `pkgrel`.)
- **Deliver (sideload to handset)**:
  ```sh
  . ./activate.sh && pmbootstrap sideload <package>
  ```