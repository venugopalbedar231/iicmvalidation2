import { AlertTriangle, BookOpen, Download, FileText, History, Layers, RefreshCw } from 'lucide-react';
import { useEffect, useState } from 'react';

import { CompetitionDetailsPanel } from '../components/CompetitionDetailsPanel';
import { NewSubmissionCard } from '../components/NewSubmissionCard';
import { Stage1ProcessingPanel } from '../components/Stage1ProcessingPanel';
import { StatusBadge } from '../components/StatusBadge';
import { SystemHealthPanel } from '../components/SystemHealthPanel';
import type { BackendHealthHookResult } from '../hooks/useBackendHealth';
import type { CompetitionsHookResult } from '../hooks/useCompetitions';
import {
  fetchRecentSubmissions,
  getProcessedDownloadUrl,
} from '../services/submissionService';
import type { NavSectionId } from '../types/navigation';
import type { SubmissionRecord } from '../types/submission';
import { formatBytes, formatDateTime } from '../utils/format';

interface PlaceholderPageProps {
  section: Exclude<NavSectionId, 'dashboard' | 'evidence'>;
  backend: BackendHealthHookResult;
  competitions: CompetitionsHookResult;
}

export function PlaceholderPage({
  section,
  backend,
  competitions,
}: PlaceholderPageProps) {
  const [historyItems, setHistoryItems] = useState<SubmissionRecord[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [selectedHistoryId, setSelectedHistoryId] = useState<string | null>(null);

  const loadHistory = async () => {
    setHistoryLoading(true);
    setHistoryError(null);
    try {
      const res = await fetchRecentSubmissions(25);
      setHistoryItems(res.submissions);
    } catch (err) {
      setHistoryError(
        err instanceof Error ? err.message : 'Unable to fetch submission history.',
      );
    } finally {
      setHistoryLoading(false);
    }
  };

  useEffect(() => {
    if (section === 'history') {
      void loadHistory();
    }
  }, [section]);

  if (section === 'new-submission') {
    return (
      <div className="space-y-6">
        <div className="border-b border-slate-800/80 pb-5">
          <h1 className="text-2xl font-semibold tracking-tight text-slate-100">
            New Submission &amp; Rulebook Explorer
          </h1>
          <p className="mt-1.5 text-sm text-slate-400">
            Inspect centralized official competition rules and prepare submission bundles for the
            automated validation pipeline.
          </p>
        </div>

        <NewSubmissionCard competitionsState={competitions} />

        <section className="rounded-lg border border-slate-800/90 bg-surface p-6">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-4">
            <div className="flex items-center gap-2">
              <Layers className="h-4 w-4 text-sky-400" aria-hidden="true" />
              <h2 className="text-sm font-semibold text-slate-100">
                Registered Digital Arts Cup Competitions ({competitions.competitions.length})
              </h2>
            </div>
            <StatusBadge tone="healthy" label="Loaded from /api/v1/competitions" />
          </div>
          <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
            {competitions.competitions.map((comp) => {
              const isSelected = comp.competition_id === competitions.selectedCompetitionId;
              return (
                <button
                  key={comp.competition_id}
                  type="button"
                  onClick={() => competitions.setSelectedCompetitionId(comp.competition_id)}
                  className={`rounded-md border p-4 text-left transition-colors ${
                    isSelected
                      ? 'border-sky-500/70 bg-elevated ring-1 ring-inset ring-sky-500/40'
                      : 'border-slate-800 bg-elevated/60 hover:border-slate-700 hover:bg-elevated'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-xs font-semibold text-sky-400">
                      {comp.short_code} · {comp.cup_points} pts
                    </span>
                    <span className="text-[11px] text-slate-500">{comp.event_type}</span>
                  </div>
                  <p className="mt-1.5 text-sm font-medium text-slate-100">
                    {comp.display_name}
                  </p>
                  <p className="mt-1 line-clamp-2 text-xs text-slate-400">
                    {comp.description}
                  </p>
                  <div className="mt-3 flex flex-wrap items-center gap-2 font-mono text-[11px] text-slate-500">
                    <span className="inline-flex items-center gap-1">
                      <BookOpen className="h-3 w-3 text-slate-400" aria-hidden="true" />
                      p.{comp.rulebook_pages[0]}–{comp.rulebook_pages[comp.rulebook_pages.length - 1]}
                    </span>
                    <span>·</span>
                    <span>{comp.rule_count} rules</span>
                    {comp.ambiguity_count > 0 && (
                      <span className="inline-flex items-center gap-1 text-amber-300">
                        <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                        {comp.ambiguity_count}
                      </span>
                    )}
                  </div>
                </button>
              );
            })}
          </div>
        </section>

        <CompetitionDetailsPanel
          competition={competitions.selectedDetail}
          isLoading={competitions.isLoadingDetail || competitions.isLoadingList}
          error={competitions.detailError || competitions.listError}
          onRetry={competitions.reload}
        />
      </div>
    );
  }

  if (section === 'settings') {
    return (
      <div className="space-y-6">
        <div className="border-b border-slate-800/80 pb-5">
          <h1 className="text-2xl font-semibold tracking-tight text-slate-100">
            Settings &amp; Runtime Diagnostics
          </h1>
          <p className="mt-1.5 text-sm text-slate-400">
            Live service health, environment telemetry, and competition configuration overview.
          </p>
        </div>

        <SystemHealthPanel backend={backend} />

        <section className="rounded-lg border border-slate-800/90 bg-surface p-6">
          <h2 className="text-sm font-semibold text-slate-100">
            Storage &amp; Pipeline Policy
          </h2>
          <dl className="mt-4 grid grid-cols-1 gap-4 text-xs sm:grid-cols-2">
            <div className="rounded-md border border-slate-800 bg-canvas/70 p-4">
              <dt className="font-mono uppercase tracking-wider text-slate-500">
                Original File Preservation
              </dt>
              <dd className="mt-1.5 text-slate-300">
                Raw uploads are isolated in <code className="text-sky-300">storage/uploads</code> and never overwritten by converted artifacts in <code className="text-sky-300">storage/processed</code>.
              </dd>
            </div>
            <div className="rounded-md border border-slate-800 bg-canvas/70 p-4">
              <dt className="font-mono uppercase tracking-wider text-slate-500">
                Access Model
              </dt>
              <dd className="mt-1.5 text-slate-300">
                Open internal TSG deployment without authentication or RBAC overhead. API traffic uses configurable CORS origins and environment-scoped backend credentials.
              </dd>
            </div>
          </dl>
        </section>
      </div>
    );
  }

  if (section === 'history') {
    return (
      <div className="space-y-6">
        <div className="flex flex-wrap items-end justify-between gap-3 border-b border-slate-800/80 pb-5">
          <div>
            <h1 className="text-2xl font-semibold tracking-tight text-slate-100">
              Submission History
            </h1>
            <p className="mt-1.5 text-sm text-slate-400">
              Audited submissions persisted in the configured database with Stage 1 validation logs and processed ZIP downloads.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadHistory()}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-700 bg-elevated px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${historyLoading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>

        {historyError && (
          <div className="rounded-md border border-rose-500/35 bg-rose-500/10 p-3 text-xs text-rose-200">
            {historyError}
          </div>
        )}

        {historyItems.length === 0 && !historyLoading ? (
          <section className="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-800 bg-surface px-6 py-16 text-center">
            <div className="rounded-full border border-slate-800 bg-elevated p-3.5 text-slate-400">
              <History className="h-6 w-6" aria-hidden="true" />
            </div>
            <h2 className="mt-4 text-base font-semibold text-slate-100">
              No submissions recorded yet
            </h2>
            <p className="mt-1.5 max-w-md text-sm text-slate-400">
              Upload a submission on the Dashboard or New Submission page to run Stage 1 validation and see it recorded here.
            </p>
          </section>
        ) : (
          <section className="overflow-x-auto rounded-lg border border-slate-800 bg-surface">
            <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
              <thead className="bg-elevated/80 text-[11px] uppercase tracking-wider text-slate-400">
                <tr>
                  <th className="px-4 py-3 font-medium">Submission</th>
                  <th className="px-4 py-3 font-medium">Competition</th>
                  <th className="px-4 py-3 font-medium">Status</th>
                  <th className="px-4 py-3 font-medium">Files / Converted</th>
                  <th className="px-4 py-3 font-medium">Uploaded</th>
                  <th className="px-4 py-3 font-medium">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {historyItems.map((sub) => {
                  const canDownload =
                    sub.status === 'completed' || sub.status === 'completed_with_warnings';
                  return (
                    <tr
                      key={sub.id}
                      onClick={() => setSelectedHistoryId(sub.id)}
                      className={`cursor-pointer transition-colors hover:bg-elevated/60 ${
                        selectedHistoryId === sub.id ? 'bg-elevated/70' : ''
                      }`}
                    >
                      <td className="px-4 py-3">
                        <p className="font-mono font-medium text-slate-200">
                          {sub.original_filename}
                        </p>
                        <p className="font-mono text-[11px] text-slate-500">
                          {sub.id} · {formatBytes(sub.total_size_bytes)}
                        </p>
                      </td>
                      <td className="px-4 py-3 text-slate-300">{sub.competition_name}</td>
                      <td className="px-4 py-3 font-mono text-slate-200">{sub.status}</td>
                      <td className="px-4 py-3 font-mono text-slate-300">
                        {sub.total_files} total · {sub.converted_files} conv ·{' '}
                        {sub.manual_review_files} review
                      </td>
                      <td className="px-4 py-3 text-slate-400">
                        {formatDateTime(sub.uploaded_at)}
                      </td>
                      <td className="px-4 py-3" onClick={(e) => e.stopPropagation()}>
                        <div className="flex items-center gap-2">
                          <button
                            type="button"
                            onClick={() => setSelectedHistoryId(sub.id)}
                            className="rounded border border-slate-700 bg-elevated px-2 py-1 text-[11px] text-slate-200 hover:border-sky-500/50"
                          >
                            Inspect
                          </button>
                          {canDownload && (
                            <a
                              href={getProcessedDownloadUrl(sub.id)}
                              download
                              className="inline-flex items-center gap-1 rounded border border-sky-500/40 bg-sky-500/15 px-2 py-1 text-[11px] text-sky-200 hover:bg-sky-500/25"
                            >
                              <Download className="h-3 w-3" />
                              ZIP
                            </a>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </section>
        )}

        {selectedHistoryId && (
          <Stage1ProcessingPanel submissionId={selectedHistoryId} />
        )}
      </div>
    );
  }

  const Icon = FileText;

  return (
    <div className="space-y-6">
      <div className="border-b border-slate-800/80 pb-5">
        <h1 className="text-2xl font-semibold tracking-tight text-slate-100">
          Audit Reports
        </h1>
        <p className="mt-1.5 text-sm text-slate-400">
          Consolidated per-submission audit reports across format, reference, and AI detection stages.
        </p>
      </div>

      <section className="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-800 bg-surface px-6 py-16 text-center">
        <div className="rounded-full border border-slate-800 bg-elevated p-3.5 text-slate-400">
          <Icon className="h-6 w-6" aria-hidden="true" />
        </div>
        <div className="mt-4">
          <StatusBadge tone="development" label="Scheduled for Upcoming Iterations" />
        </div>
        <h2 className="mt-3 text-base font-semibold text-slate-100">
          Consolidated report generator not yet active
        </h2>
        <p className="mt-1.5 max-w-md text-sm text-slate-400">
          Exportable final reports will populate here once pipeline Stages 2–3 and consolidated reporting services are implemented. Stage 1 processing manifests are included in each processed ZIP download.
        </p>
      </section>
    </div>
  );
}
