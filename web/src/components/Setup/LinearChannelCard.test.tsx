import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, type LinearChannelStatus } from '../../api/client';
import { LinearChannelCard } from './LinearChannelCard';

vi.mock('../../api/client', () => ({
  api: {
    linearStatus: vi.fn(),
    linearSaveApp: vi.fn(),
    linearConnect: vi.fn(),
    linearAuthorization: vi.fn(),
    linearCancel: vi.fn(),
    linearDisconnect: vi.fn(),
    linearMembers: vi.fn(),
    linearSetMember: vi.fn(),
  },
}));

const empty: LinearChannelStatus = {
  public_origin: '',
  client_id: '',
  client_secret_saved: false,
  webhook_secret_saved: false,
  oauth_callback_path: '/linear/oauth/callback',
  webhook_path: '/linear/webhook',
  webhook_events: ['AgentSessionEvent', 'OAuthAuthorization', 'PermissionChange'],
  workspace: null,
};
const saved: LinearChannelStatus = {
  ...empty,
  public_origin: 'https://nerve.example.com',
  client_id: 'my-client',
  client_secret_saved: true,
  webhook_secret_saved: true,
};
const connected: LinearChannelStatus = {
  ...saved,
  workspace: { name: 'Example Workspace', generation: 'grant-1', needs_reauthorization: false, last_webhook_at: null },
};

describe('Linear channel setup', () => {
  beforeEach(() => vi.resetAllMocks());

  it('prepares a private app and connects the workspace without echoing secrets', async () => {
    const user = userEvent.setup();
    const changed = vi.fn();
    vi.mocked(api.linearStatus).mockResolvedValueOnce(empty).mockResolvedValueOnce(connected);
    vi.mocked(api.linearSaveApp).mockResolvedValue(saved);
    vi.mocked(api.linearConnect).mockResolvedValue({ attempt: 'attempt-1', url: 'https://linear.app/oauth/authorize' });
    vi.mocked(api.linearAuthorization).mockResolvedValue({ status: 'succeeded', detail: null });
    render(<LinearChannelCard onConnectionChange={changed} />);

    await user.type(await screen.findByLabelText('Public HTTPS URL'), saved.public_origin);
    const href = screen.getByRole('link', { name: 'Create Linear app' }).getAttribute('href');
    const manifest = new URL(href!).searchParams;
    expect(manifest.get('distribution')).toBe('private');
    expect(manifest.get('oauth.redirect_uris')).toBe(saved.public_origin + empty.oauth_callback_path);
    expect(manifest.get('webhook.url')).toBe(saved.public_origin + empty.webhook_path);
    expect(manifest.getAll('webhook.resourceTypes')).toEqual(empty.webhook_events);

    await user.type(screen.getByLabelText('OAuth Client ID'), saved.client_id);
    await user.type(screen.getByLabelText('OAuth Client Secret'), 'client-secret');
    await user.type(screen.getByLabelText('Webhook signing secret'), 'signing-secret');
    await user.click(screen.getByRole('button', { name: 'Save app settings' }));
    expect(api.linearSaveApp).toHaveBeenCalledWith({
      client_id: saved.client_id, public_origin: saved.public_origin,
      client_secret: 'client-secret', webhook_secret: 'signing-secret',
    });
    expect(screen.getByLabelText('OAuth Client Secret')).toHaveValue('');
    await user.click(screen.getByRole('button', { name: 'Connect Linear' }));
    expect(screen.getByRole('link', { name: 'Continue in Linear' })).toHaveAttribute('target', '_blank');
    expect(await screen.findByText('Example Workspace', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(changed).toHaveBeenCalledOnce();
  });

  it('saves confirmed member choices and requires confirmation to disconnect', async () => {
    const user = userEvent.setup();
    vi.mocked(api.linearStatus).mockResolvedValueOnce(connected).mockResolvedValueOnce(saved);
    vi.mocked(api.linearMembers).mockResolvedValue([{ id: 'alice', name: 'Alice', active: true, enabled: false }]);
    vi.mocked(api.linearSetMember).mockResolvedValue({ enabled: true });
    vi.mocked(api.linearDisconnect).mockResolvedValue({ revoked: false });
    render(<LinearChannelCard onConnectionChange={vi.fn()} />);

    await user.click(await screen.findByRole('button', { name: 'Manage members' }));
    const alice = await screen.findByRole('checkbox', { name: 'Alice' });
    expect(alice).not.toBeChecked();
    await user.click(alice);
    expect(api.linearSetMember).toHaveBeenCalledWith('alice', 'grant-1', true);
    await waitFor(() => expect(alice).toBeChecked());

    await user.click(screen.getByRole('button', { name: 'Disconnect workspace' }));
    expect(api.linearDisconnect).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Confirm disconnect' }));
    expect(api.linearDisconnect).toHaveBeenCalledWith('grant-1');
    expect(await screen.findByText(/Linear did not confirm revocation/)).toBeInTheDocument();
  });
});
