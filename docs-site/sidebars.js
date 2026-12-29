// @ts-check
// Public documentation navigation; both locales use the same page ids.

/** @type {import('@docusaurus/plugin-content-docs').SidebarsConfig} */
const sidebars = {
  main: [
    {
      type: 'category',
      label: 'I · Overview',
      collapsed: false,
      collapsible: true,
      items: [
        'introduction/what-is-custos',
        'introduction/trust-model',
        'introduction/architecture-at-a-glance',
      ],
    },
    {
      type: 'category',
      label: 'II · Getting Started',
      items: [
        'getting-started/installation',
        'getting-started/standalone-sandbox',
        'getting-started/enrollment',
        'getting-started/first-sandbox-run',
        'getting-started/first-deployment-spec',
      ],
    },
    {
      type: 'category',
      label: 'III · Core Concepts',
      items: [
        'concepts/deployment-spec-vs-instance',
        'concepts/trading-modes',
        'concepts/live-execution-gate',
        'concepts/reconcile-loop',
        'concepts/runner-fact',
      ],
    },
    {
      type: 'category',
      label: 'IV · Operator Guide',
      items: [
        'operator-guide/deployment',
        'operator-guide/offline-testnet',
        'operator-guide/credential-vault',
        'operator-guide/readiness-health',
        'operator-guide/runtime-log-observability',
        'operator-guide/strategy-priced-stops',
        'operator-guide/emergency-playbook',
        'operator-guide/troubleshooting',
      ],
    },
    {
      type: 'category',
      label: 'V · Non-Custodial Trust Model',
      items: [
        'trust-model/red-lines',
        'trust-model/keys-never-leave-the-host',
        'trust-model/live-execution-is-gated',
        'trust-model/safety-survives-disconnect',
        'trust-model/exact-money-arithmetic',
        'trust-model/signed-release-chain',
        'trust-model/audit-checklist',
      ],
    },
    {
      type: 'category',
      label: 'VI · Integration Guide',
      items: [
        'integration/gateway-contract-v1',
        'integration/consuming-runner-fact',
        'integration/contract-versioning',
        'integration/reference-implementations',
      ],
    },
    {
      type: 'category',
      label: 'VII · Engines',
      items: [
        'engines/nautilus-trader',
        'engines/binance',
        'engines/sodex',
        'engines/sandbox-simulation-host',
        'engines/engine-roadmap',
      ],
    },
    {
      type: 'category',
      label: 'VIII · Strategy Toolkit',
      items: [
        'toolkit/overview',
        'toolkit/stops-and-limits',
        'toolkit/strategy-priced-stops',
        'toolkit/artifact-signing',
        'toolkit/artifact-materialization',
      ],
    },
    {
      type: 'category',
      label: 'IX · Reference',
      items: [
        'reference/cli',
        'reference/configuration',
        'reference/json-schema',
        'reference/nats-subjects',
      ],
    },
    {
      type: 'category',
      label: 'X · Release & Governance',
      items: [
        'release-governance/release-status',
        'release-governance/semver-lts',
        'release-governance/upgrade-paths',
        'release-governance/security-policy',
        'release-governance/contributing',
        'release-governance/license',
        'release-governance/changelog',
      ],
    },
  ],
};

module.exports = sidebars;
