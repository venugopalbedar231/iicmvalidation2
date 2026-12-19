import {
  Cog,
  Database,
  HardDrive,
  RefreshCw,
  Server,
  Zap,
} from 'lucide-react';

import type { BackendHealthHookResult } from '../hooks/useBackendHealth';
import { API_BASE_URL } from '../services/api';
import { formatLatency, formatTime } from '../utils/format';
import { StatusBadge } from './StatusBadge';

interface SystemHealthPanelProps {
  backend: BackendHealthHookResult;
}

export function SystemHealthPanel({ backend }: SystemHealthPanelProps) {
  const { connectionState, health, error, lastChecked, roundTripMs, isRefreshing, refresh } =
    backend;

  const badgeLabel =
    connectionState === 'connected'
      ? 'Backend Connected'
      : connectionState === 'degraded'
        ? 'API Up · Dependency Degraded'
        : connectionState === 'offline'
          ? 'Backend Unreachable'
          : 'Checking Backend';

  return (
    <section
      aria-labelledby="system-health-heading"
      className="rounded-lg border border-slate-800/90 bg-surface p-6 shadow-sm"
    >
      <div className="flex flex-col gap-3 border-b border-slate-800/80 pb-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex flex-wrap items-center gap-2.5">
            <h2
              id="system-health-heading"
              className="text-base font-semibold text-slate-100"
            >
              Live Backend &amp; Infrastructure Health
            </h2>
            <StatusBadge tone={connectionState} label={badgeLabel} />
          </div>
          <p className="mt-1 font-mono text-xs text-slate-500">
            Endpoint: {API_BASE_URL || '(same-origin)'}/api/v1/health · Last checked:{' '}
            {formatTime(lastChecked)}
            {roundTripMs !== null ? ` · RTT ${formatLatency(roundTripMs)}` : ''}
          </p>
        </div>

        <button
          type="button"
          onClick={refresh}
          disabled={isRefreshing}
          className="inline-flex items-center gap-1.5 self-start rounded-md border border-slate-700 bg-elevated px-3 py-1.5 text-xs font-medium text-slate-200 transition-colors hover:border-slate-600 hover:bg-slate-800 disabled:opacity-60 sm:self-auto"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          Refresh Status
        </button>
      </div>

      {error && (
        <div className="mt-4 rounded-md border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
          <p className="font-medium">Unable to communicate with FastAPI backend</p>
          <p className="mt-1 font-mono text-rose-300/90">{error}</p>
        </div>
      )}

      {health ? (
        <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-5">
          <div className="rounded-md border border-slate-800 bg-elevated/60 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
                <Server className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                FastAPI App
              </span>
              <StatusBadge tone="healthy" label={health.application.status.toUpperCase()} />
            </div>
            <p className="mt-2 font-mono text-xs text-slate-400">
              v{health.application.version} · {health.application.environment}
            </p>
          </div>

          <div className="rounded-md border border-slate-800 bg-elevated/60 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
                <Database className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                {health.dependencies.database.detail.toLowerCase().includes('sqlite')
                  ? 'SQLite'
                  : 'PostgreSQL'}
              </span>
              <StatusBadge
                tone={health.dependencies.database.status}
                label={health.dependencies.database.status}
              />
            </div>
            <p className="mt-2 font-mono text-xs text-slate-400">
              Latency: {formatLatency(health.dependencies.database.latency_ms)}
            </p>
          </div>

          <div className="rounded-md border border-slate-800 bg-elevated/60 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
                <Zap className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                {health.dependencies.worker.queues.includes('local-background')
                  ? 'Task Queue'
                  : 'Redis'}
              </span>
              <StatusBadge
                tone={health.dependencies.redis.status}
                label={health.dependencies.redis.status}
              />
            </div>
            <p className="mt-2 font-mono text-xs text-slate-400">
              {health.dependencies.worker.queues.includes('local-background')
                ? 'In-process mode'
                : `Latency: ${formatLatency(health.dependencies.redis.latency_ms)}`}
            </p>
          </div>

          <div className="rounded-md border border-slate-800 bg-elevated/60 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
                <Cog className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                {health.dependencies.worker.queues.includes('local-background')
                  ? 'Background Worker'
                  : 'RQ Worker'}
              </span>
              <StatusBadge
                tone={health.dependencies.worker.status}
                label={health.dependencies.worker.status}
              />
            </div>
            <p className="mt-2 font-mono text-xs text-slate-400">
              Active: {health.dependencies.worker.active_workers} ·{' '}
              {health.dependencies.worker.queues.join(', ')}
            </p>
          </div>

          <div className="rounded-md border border-slate-800 bg-elevated/60 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
                <HardDrive className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                Storage
              </span>
              <StatusBadge
                tone={health.dependencies.storage.status}
                label={health.dependencies.storage.status}
              />
            </div>
            <p className="mt-2 font-mono text-xs text-slate-400">
              {health.dependencies.storage.directories.length}/5 directories ready
            </p>
          </div>
        </div>
      ) : (
        !error && (
          <p className="mt-4 text-xs text-slate-500">
            Querying backend health endpoint...
          </p>
        )
      )}
    </section>
  );
}
