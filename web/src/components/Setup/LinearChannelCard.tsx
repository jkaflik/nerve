import { useCallback, useEffect, useState } from 'react';
import {
  api, type LinearAuthorization, type LinearAuthorizationStatus, type LinearChannelStatus, type LinearMember,
} from '../../api/client';
import { Button, Checkbox, TextField } from '../ui';
import { ExternalLink, ListTodo } from '../ui/icons';
import { Field } from './Field';
import { Notice } from './Notice';

function httpsOrigin(value: string): string {
  try {
    const url = new URL(value.trim());
    if (
      url.protocol === 'https:' && url.pathname === '/' && !url.username && !url.password
      && !/[?#\\\s]/.test(value.trim())
    ) return url.origin;
  } catch {
    // An unfinished address is not a link.
  }
  return '';
}

function linearAppUrl(origin: string, channels: LinearChannelStatus): string {
  const manifest = new URLSearchParams({
    distribution: 'private',
    'developer.name': 'Nerve',
    'oauth.client_name': 'Nerve',
    'oauth.client_uri': 'https://github.com/ClickHouse/nerve',
    'oauth.redirect_uris': origin + channels.oauth_callback_path,
    'oauth.grant_types': 'authorization_code',
    'webhook.enabled': 'true',
    'webhook.url': origin + channels.webhook_path,
  });
  for (const event of channels.webhook_events) manifest.append('webhook.resourceTypes', event);
  return `https://linear.app/settings/api/applications/new?${manifest}`;
}

function errorText(error: unknown) {
  return error instanceof Error ? error.message : 'The Linear request failed. Try again.';
}

export function LinearChannelCard({ onConnectionChange }: { onConnectionChange: () => void }) {
  const [status, setStatus] = useState<LinearChannelStatus | null>(null);
  const [originDraft, setOriginDraft] = useState<string | null>(null);
  const [clientIdDraft, setClientIdDraft] = useState<string | null>(null);
  const [clientSecret, setClientSecret] = useState('');
  const [webhookSecret, setWebhookSecret] = useState('');
  const [authorization, setAuthorization] = useState<LinearAuthorization | null>(null);
  const [members, setMembers] = useState<LinearMember[] | null>(null);
  const [filter, setFilter] = useState('');
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void api.linearStatus().then(
      (result) => { if (active) setStatus(result); },
      (err: unknown) => { if (active) setError(errorText(err)); },
    );
    return () => { active = false; };
  }, []);

  const settleAuthorization = useCallback(async (result: LinearAuthorizationStatus) => {
    if (result.status === 'succeeded') {
      setStatus(await api.linearStatus());
      setMembers(null);
      setError(null);
      setNotice('Linear is authorized. Choose which members may use Nerve.');
      onConnectionChange();
    } else if (result.status === 'expired' || result.status === 'error') {
      setError(result.detail ?? 'Linear authorization expired. Try connecting again.');
    }
    setAuthorization(null);
  }, [onConnectionChange]);

  const attempt = authorization?.attempt;
  useEffect(() => {
    if (!attempt) return;
    let active = true;
    let timer: number;
    const check = async () => {
      try {
        const result = await api.linearAuthorization(attempt);
        if (!active) return;
        if (result.status === 'pending' || result.status === 'processing') {
          timer = window.setTimeout(() => void check(), 1500);
        } else {
          await settleAuthorization(result);
        }
      } catch (err) {
        if (!active) return;
        setError(errorText(err));
        // A transient failure does not mean Linear rejected authorization.
        timer = window.setTimeout(() => void check(), 3000);
      }
    };
    timer = window.setTimeout(() => void check(), 1500);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [attempt, settleAuthorization]);

  const run = async (operation: () => Promise<void>) => {
    setError(null);
    setNotice(null);
    setBusy(true);
    try {
      await operation();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const origin = originDraft ?? status?.public_origin ?? '';
  const canonicalOrigin = httpsOrigin(origin);
  const clientId = clientIdDraft ?? status?.client_id ?? '';
  const workspace = status?.workspace;
  const dirty = !!status && (
    origin !== status.public_origin || clientId !== status.client_id || !!clientSecret || !!webhookSecret
  );
  const ready = status?.client_secret_saved && status?.webhook_secret_saved;
  const locked = busy || !!authorization;
  const query = filter.trim().toLowerCase();
  const visibleMembers = members?.filter((member) => (
    `${member.name} ${member.id}`.toLowerCase().includes(query)
  ));

  const save = () => run(async () => {
    setStatus(await api.linearSaveApp({
      public_origin: canonicalOrigin,
      client_id: clientId.trim(),
      client_secret: clientSecret.trim(),
      webhook_secret: webhookSecret.trim(),
    }));
    setOriginDraft(null);
    setClientIdDraft(null);
    setClientSecret('');
    setWebhookSecret('');
    setNotice('Linear app settings saved.');
  });

  return (
    <section
      aria-label="Linear"
      className="flex flex-col gap-3 rounded-lg border border-border bg-surface-raised p-4"
      onKeyDown={(event) => {
        if (event.key === 'Enter' && event.target instanceof HTMLInputElement && event.target.type !== 'checkbox') {
          event.preventDefault();
        }
      }}
    >
      <h2 className="flex items-center gap-2 text-sm font-medium text-text"><ListTodo size={16} />Linear</h2>
      {error && <Notice tone="error">{error}</Notice>}
      {notice && <Notice tone="info">{notice}</Notice>}
      {!status ? (
        error ? <div><Button disabled={busy} onClick={() => void run(async () => setStatus(await api.linearStatus()))}>Retry</Button></div>
          : <p role="status" className="text-sm text-text-muted">Loading Linear settings…</p>
      ) : (
        <>
          <p className="text-sm text-text-muted">Let people mention or delegate issues to Nerve and get replies in Linear.</p>
          {workspace && (
            <div className="space-y-1 text-sm text-text-muted">
              <p><strong className="text-text">{workspace.name}</strong> · {workspace.needs_reauthorization ? 'Reauthorization needed' : 'Authorized'}</p>
              <p>{workspace.last_webhook_at
                ? `Last verified delivery: ${new Date(workspace.last_webhook_at).toLocaleString()}`
                : 'No Agent Session event received yet. Check webhook delivery in Linear if a mention does not arrive.'}</p>
              <Button variant="ghost" size="xs" disabled={locked} onClick={() => void run(async () => {
                const refreshed = await api.linearStatus();
                if (refreshed.workspace?.generation !== workspace.generation) setMembers(null);
                setStatus(refreshed);
                onConnectionChange();
              })}>Refresh status</Button>
            </div>
          )}
          <details open={!workspace || undefined} className="text-sm">
            <summary className="cursor-pointer font-medium text-text">Linear app settings</summary>
            <div className="mt-3 flex flex-col gap-3">
              <Field label="Public HTTPS URL" help="Your proxy must forward the OAuth callback and webhook to this Nerve server.">
                <TextField value={origin} placeholder="https://nerve.example.com" onChange={(e) => setOriginDraft(e.target.value)} disabled={locked} />
              </Field>
              {canonicalOrigin && (
                <div className="space-y-1">
                  <a
                    href={linearAppUrl(canonicalOrigin, status)}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-accent underline underline-offset-2"
                  >
                    Create Linear app <ExternalLink size={13} />
                  </a>
                  <p className="break-all text-xs text-text-dim">OAuth callback: {canonicalOrigin}{status.oauth_callback_path}</p>
                  <p className="break-all text-xs text-text-dim">Webhook: {canonicalOrigin}{status.webhook_path}</p>
                </div>
              )}
              <Field label="OAuth Client ID">
                <TextField value={clientId} onChange={(e) => setClientIdDraft(e.target.value)} autoComplete="off" disabled={locked || !!workspace} />
              </Field>
              <Field label="OAuth Client Secret" help={status.client_secret_saved ? 'Saved. Leave blank to keep it.' : undefined}>
                <TextField type="password" autoComplete="new-password" value={clientSecret} onChange={(e) => setClientSecret(e.target.value)} disabled={locked} />
              </Field>
              <Field label="Webhook signing secret" help={status.webhook_secret_saved ? 'Saved. Leave blank to keep it.' : undefined}>
                <TextField type="password" autoComplete="new-password" value={webhookSecret} onChange={(e) => setWebhookSecret(e.target.value)} disabled={locked} />
              </Field>
              <div><Button disabled={locked || !dirty || !canonicalOrigin || !clientId.trim()} onClick={() => void save()}>Save app settings</Button></div>
            </div>
          </details>
          <div className="flex flex-wrap items-center gap-2">
            {authorization ? (
              <>
                <a href={authorization.url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-sm text-accent underline underline-offset-2">
                  Continue in Linear <ExternalLink size={13} />
                </a>
                <Button variant="ghost" disabled={busy} onClick={() => void run(async () => {
                  await settleAuthorization(await api.linearCancel(authorization.attempt));
                })}>Cancel authorization</Button>
              </>
            ) : (
              <Button disabled={busy || dirty || !ready} onClick={() => void run(async () => setAuthorization(await api.linearConnect()))}>
                {workspace ? 'Reauthorize workspace' : 'Connect Linear'}
              </Button>
            )}
            {workspace && !workspace.needs_reauthorization && (
              <Button variant="secondary" disabled={locked} onClick={() => void run(async () => {
                setMembers(await api.linearMembers(workspace.generation));
              })}>{members ? 'Refresh members' : 'Manage members'}</Button>
            )}
            {workspace && !confirmDisconnect && (
              <Button variant="dangerGhost" disabled={locked} onClick={() => setConfirmDisconnect(true)}>Disconnect workspace</Button>
            )}
          </div>
          {workspace && confirmDisconnect && (
            <div role="group" aria-label="Confirm Linear disconnection" className="space-y-2">
              <p className="text-sm text-text-muted">Nerve will stop accepting requests from {workspace.name} and remove its member access settings.</p>
              <div className="flex gap-2">
                <Button variant="danger" disabled={locked} onClick={() => void run(async () => {
                  const result = await api.linearDisconnect(workspace.generation);
                  setConfirmDisconnect(false);
                  setMembers(null);
                  setStatus(await api.linearStatus());
                  setNotice(result.revoked
                    ? 'Linear workspace disconnected.'
                    : 'Workspace disconnected from Nerve. Linear did not confirm revocation; remove the app authorization in Linear.');
                  onConnectionChange();
                })}>Confirm disconnect</Button>
                <Button variant="ghost" disabled={locked} onClick={() => setConfirmDisconnect(false)}>Keep workspace</Button>
              </div>
            </div>
          )}
          {workspace && members && !workspace.needs_reauthorization && (
            <div aria-busy={busy} className="flex flex-col gap-2 border-t border-border pt-3">
              <h3 className="text-sm font-medium text-text">Member access</h3>
              <p className="text-sm text-text-muted">Enable the members who can ask Nerve to work on issues they can access.</p>
              <TextField type="search" aria-label="Filter Linear members" placeholder="Filter members…" value={filter} onChange={(e) => setFilter(e.target.value)} />
              <ul className="max-h-64 space-y-2 overflow-auto">
                {visibleMembers?.map((member) => (
                  <li key={member.id}>
                    <Checkbox
                      checked={member.enabled}
                      label={member.active ? member.name : `${member.name} · no longer active`}
                      disabled={locked}
                      onChange={(event) => {
                        const enabled = event.target.checked;
                        void run(async () => {
                          const result = await api.linearSetMember(member.id, workspace.generation, enabled);
                          setMembers((current) => current?.map((item) => item.id === member.id
                            ? { ...item, enabled: result.enabled } : item) ?? null);
                        });
                      }}
                    />
                  </li>
                ))}
              </ul>
              {!visibleMembers?.length && <p className="text-sm text-text-muted">No matching Linear members.</p>}
            </div>
          )}
        </>
      )}
    </section>
  );
}
