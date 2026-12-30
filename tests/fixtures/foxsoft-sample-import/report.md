# FOXsoft import report: Sample

Everything below is generated; automations start **disabled** (`initial_state: false`).

## Imported

- PressButton events skipped (tablet button state): 1
- automations (command): 3
- automations (input): 2
- automations (time): 2
- automations (timer): 1
- fade times ignored: 1
- queries dropped (state tracking reads levels itself): 1
- scripts: 6
- timers (restorable): 1
- Mem helpers: 1
- forwarding rules: 2
- names: 7
- meta groups: 1

## Not imported

### Calls to scenes that do not exist (1)
- Night off → Missing scene

### Scenes that write device configuration (not imported) (1)
- Store kitchen scene: 1 writes, e.g. G1 Store DTR as scene

### Tablet-only DimmerSceneUp (use the light entity) (1)
- Kitchen +

### Toggle state follows only the script itself (tablet button state not imported) (1)
- Hall / toggle

### Unsupported time triggers (1)
- Kitchen on: Holiday

## Wall buttons and sensors that depend on FOXsoft

Inputs whose function needs FOXsoft (now: the imported automations or forwarding):

- b0 cA10/IN1 (IT1-PushBtns, local: -): event 2 → Kitchen on
- b0 cA11/IN0 (IT1-PushBtns, local: A5): acts on A5, forwarded to b1; event 2 → Kitchen off
