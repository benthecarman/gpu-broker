# GPU Broker Paseo Plugin

Shows live GPU utilization, memory, and lease status from `gpu-broker` in Paseo's sidebar footer, matching `host-monitor`'s compact footer style.

## Install

From this repo on the Paseo daemon host:

```bash
paseo plugin install /home/ben/projects/gpu-broker/paseo-plugin
```

## Development

```bash
cd paseo-plugin
npm install
npm run typecheck
npm test
paseo plugin reload gpu-broker
```
