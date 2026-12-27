# First shared scene

Use the simulator first. You can check the wiring, preview a route, run it
and see a protection rule refuse a different route. No physical matrix has
been verified with this version of the hub.

## Try it without hardware

From a checkout containing `tools/multi_matrix_stack.py`, follow the
[development setup](../CONTRIBUTING.md) with Python 3.12. In the activated
environment, run this from the repository root.

```sh
python tools/multi_matrix_stack.py
```

On Linux the temporary directory needs to be on local ext4 for registry
creation. If the system temporary directory uses tmpfs, point `TMPDIR` to
a private directory you own on ext4 before starting the demo.

1. Open [All matrices](http://127.0.0.1:18100/ui/multi-matrix). Wait for
   **Console matrix**, **PC matrix** and **Room matrix** to say **Connected**.
   Use only the supplied simulated devices for this exercise.
2. Under **Scenes**, choose **Run** on **Four consoles in the rooms**.
   Check the preview, then choose **Run now**. Look for **Done. Every step
   is confirmed.** The simulator starts with matching input and output
   numbers, so the picture may already be correct.
3. Return to **Scenes** and choose **New scene**. Give it a name, select
   **Add a picture**, and choose **Desk PC** on **Capture card**. Select
   **Preview**. The hub should explain that a private picture would reach
   the capture card. Preview sends no switching commands.
4. Stop the demo with Ctrl+C. Its temporary installation is discarded.
   To practise setup from scratch, restart with `--empty`. The simulated
   matrices listen on `127.0.0.1`, ports `18101`, `18102` and `18103`
   when the demo uses its default port.

## Prepare an installation

**Back up before enabling shared scenes.** Stop all writers and keep the
entire data directory and Remote configuration together, including the
registry, logins and both journals. Protect the backup as you would your
passwords. Read the [upgrade and rollback procedure](planning/MULTI_MATRIX_UPGRADE.md).
Older builds cannot open the upgraded installation.

The [Docker guide](DOCKER.md) explains the local build. Until this version
is published, build from the reviewed checkout with `docker compose up -d --build`
after configuring the host and data volume. Do not assume the published
`latest` tag contains this feature. Linux containers need a writable local
ext4 volume for registry creation. Check the [server requirements](production/LINUX_INSTALL.md#install).

Set `MULTI_MATRIX_ENABLED=true` alongside the existing settings and restart
the hub. Check `/api/health` and `/api/multi-matrix`. The latter must show
both `enabled` and `running` as true. A healthy single-matrix service can
still have a failed registry import. If so, check the startup log and the
[troubleshooting table](production/LINUX_INSTALL.md) before changing any files.

The first import preserves legacy IDs. It does not verify the identity of a
physical unit, convert old scenes into shared scenes or give them authority
over newly configured devices. Keep the original settings in place.

## Set up the room

Use a trusted network. Set an admin PIN for configuration and a control
PIN for commands before giving others access. Under **All matrices → Setup**:

1. Check the time zone. For each unit, enter its confirmed address and
   login, choose **Find** and compare the model and hardware address with
   the unit. Only then name it and choose **Add this matrix**. Find logs
   in to the device. Replacing a matrix or changing its address requires
   re-entering a custom login.
2. Add the sources, displays and capture devices. Represent a capture
   card and the PC's outputs as separate devices. Name the ports and add
   each cable from its output to its input, including inter-matrix links.
3. Under **Rules**, mark **Private sources**, **Inputs that record or stream**
   and **Protected displays**. Choose **Save** and check **Matrices**.
   Removing a matrix retires its ID. Use the replacement flow to preserve
   the same position in the wiring.
4. In **Scenes**, build the route with **Add a picture**. Choose **By way of**
   when more than one cable path is possible. Check every destination in
   **Preview** before saving. Verify a simple route in a controlled test
   before enabling anything under **Buttons and schedules**.

**Protection rules cover shared scenes only.** Single-matrix controls, front
panels and other controllers can change a route during a scene. Keep other
writers away from protected paths. If a private picture must never reach a
capture device, keep that path physically disconnected. See the
[operating limits](api/MULTI_MATRIX_API_V1.md#before-you-use-it-with-real-matrices).

## When a run is interrupted

| What you see | What to do |
| --- | --- |
| A lost response | Use **Ask again** only if the scene should still run. It reuses the original request key and can start the run if the first request never arrived. |
| A run in progress | **Cancel the run** stops pending work. A sent command may still finish. Cancellation does not restore previous routes. |
| An unknown result | Treat that output as blocked. A picture alone cannot prove an old command will never arrive. Follow the [recovery procedure](production/LINUX_INSTALL.md#start-at-boot) before using **Allow again**. |
| A missed schedule | Check history. The hub records the miss and does not run it late. |
| A failed upgrade | Stop writers, preserve the failed installation and consult the [rollback guide](planning/MULTI_MATRIX_UPGRADE.md#backup-and-rollback). Restoring stale journals can lose blocks or repeat a schedule. |
