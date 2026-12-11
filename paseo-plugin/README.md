# GPU Broker Paseo Plugin

Shows live GPU utilization, memory, and lease status from `gpu-broker` in Paseo's sidebar footer, matching `host-monitor`'s compact footer style.

## Install

From GitHub:

```bash
paseo plugin install git:benthecarman/gpu-broker:paseo-plugin
```

Or from a local checkout:

```bash
paseo plugin install ./paseo-plugin
```

## Development

```bash
cd paseo-plugin
npm install
npm run typecheck
npm test
paseo plugin reload gpu-broker
```
