# Isolation dependency image example

This example derives a small image from the prepared Worker Bridge isolation image.
It installs one pinned pure Python package during the image build.
It changes nothing in the default isolation image.

The example files are listed below.

- `examples/isolation/Dockerfile` builds the derived image from a selected base image.
- `examples/isolation/requirements.txt` pins six 1.17.0 with a SHA256 hash for the wheel.
- `examples/isolation/test_dependency.py` imports six and checks the pinned version.
- `examples/isolation/wheels/` holds the staged wheel during a build and is not committed.

## Build the base image

Run build-isolation from the installed launcher before building the example.

```bash
worker-bridge build-isolation
```

The command prints the resolved local image ID for the default isolation image.
Tag that printed ID locally when a build pinned by local ID is preferred.

```bash
docker tag <image-id> worker-bridge-isolated:local-pinned
```

## Stage the wheel

Download the pinned wheel before the Docker build.
This step uses the package index and the build itself stays offline.

```bash
python -m pip download --only-binary=:all: --require-hashes -r examples/isolation/requirements.txt -d examples/isolation/wheels
```

## Build the example image

The default base reference is the current default isolation image tag.
The build also accepts a locally tagged pinned ID or a digest reference through BASE_IMAGE.
The build runs with networking disabled and installs from the staged wheel with hashes required.

Build with the default tag.

```bash
docker build --network=none --platform linux/amd64 --build-arg BASE_IMAGE=worker-bridge-isolated:2.4.5-verifier1 -t worker-bridge-six:1.17.0 -f examples/isolation/Dockerfile examples/isolation
```

Build with the locally tagged pinned ID.

```bash
docker build --network=none --platform linux/amd64 --build-arg BASE_IMAGE=worker-bridge-isolated:local-pinned -t worker-bridge-six:1.17.0 -f examples/isolation/Dockerfile examples/isolation
```

Build with a digest reference when the base image has one.

```bash
docker build --network=none --platform linux/amd64 --build-arg BASE_IMAGE=worker-bridge-isolated@sha256:<digest> -t worker-bridge-six:1.17.0 -f examples/isolation/Dockerfile examples/isolation
```

## Verify the derived image

Inspect the derived image and confirm the Linux AMD64 platform and the resolved ID.
The inherited verifier label and guest startup behaviour stay intact because the example Dockerfile adds no startup override.

```bash
docker image inspect worker-bridge-six:1.17.0
```

Run the baked example test with no container network and the nonroot guest user.
This direct run overrides the startup command for the smoke check only.

```bash
docker run --rm --network none --platform linux/amd64 --user 65532:65532 --entrypoint python worker-bridge-six:1.17.0 -B /opt/worker-bridge-example/test_dependency.py
```

## Pin the derived image for a project

Pin the derived image through the local policy CLI.
The CLI resolves the tag or ID and stores the resolved image ID in project policy.
Custom image selection belongs in this CLI path rather than the MCP execution tool.

```bash
worker-bridge policy execution /absolute/path/to/project --mode isolated --image worker-bridge-six:1.17.0
```

Protected mode may require approval.
Add the approval file option when the project uses protected mode.

```bash
worker-bridge policy execution /absolute/path/to/project --mode isolated --image worker-bridge-six:1.17.0 --approval-file /absolute/path/outside/project/approval.json
```

## Run the example in an isolated project

Copy the example test into the project test directory.
Windows operators can use Copy-Item with the same source and destination paths.

```bash
cp examples/isolation/test_dependency.py /absolute/path/to/project/tests/test_dependency.py
```

Use the following command as the isolated project check.

```bash
python -B -m unittest discover -s tests -p test_dependency.py
```

## Runtime guarantees

- Isolated containers run with networking disabled at the container level.
- The guest user is 65532 in the image and in isolated container runs.
- Root is used only for build steps before the nonroot user is restored.
- Image selection still goes through local Linux AMD64 validation before use.
- Package installation happens only during the Docker build from the staged wheel.

## Limits

- Wheel staging needs access to the package index before the build.
- The Docker build and runtime checks need no package index access.
- A missing staged wheel or base image fails the build.
- A missing or stale base image fails later image validation.
- Rebuild the base image after a Worker Bridge upgrade.
- Restage the wheel and rebuild the example image after a base rebuild.
- Pin the example image again for the project after a rebuild.
- Replace the example requirement with project requirements while keeping hash pinning.
