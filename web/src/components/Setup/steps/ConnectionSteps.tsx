import { useState } from 'react';
import {
  api,
  type ModelConnection,
  type SetupMemoryDetail,
  type SetupProviderDetail,
  type SetupState,
  type SetupStep,
} from '../../../api/client';
import { useSetupStore } from '../../../stores/setupStore';
import { Button, Select, TextField } from '../../ui';
import { Field } from '../Field';
import { StepFrame } from '../StepFrame';
import { secretManaged } from '../credentialSource';
import { TestButton } from '../TestButton';
import { MemoryStep } from './MemoryStep';
import { ProviderStep } from './ProviderStep';

type Props = { step: SetupStep; state: SetupState };

function ChatGPTLogin() {
  const [login, setLogin] = useState<Awaited<ReturnType<typeof api.startCodexLogin>>>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const start = async () => {
    setBusy(true);
    setError('');
    try {
      setLogin(await api.startCodexLogin());
    } catch {
      setError(
        'Could not start device sign-in. Check that the server has Codex and may store credentials.',
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-col items-start gap-2">
      <Button type="button" variant="secondary" disabled={busy} onClick={() => void start()}>
        {busy ? 'Checking…' : login ? 'Check sign-in' : 'Sign in with ChatGPT'}
      </Button>
      {error && <p role="alert">{error}</p>}
      {login?.signed_in && <p role="status">Signed in to ChatGPT. Test the selected model below.</p>}
      {login?.code && (
        <p>
          Open{' '}
          <a className="underline" href={login.url} target="_blank" rel="noreferrer">
            OpenAI device authorization
          </a>{' '}
          and enter <code>{login.code}</code>. Then check sign-in.
        </p>
      )}
    </div>
  );
}

function ConnectionFields({
  title,
  value,
  change,
  locked,
}: {
  title: string;
  value: ModelConnection;
  change: (next: ModelConnection) => void;
  locked: boolean;
}) {
  const [revision, setRevision] = useState(0);
  const patch = (fields: Partial<ModelConnection>) => {
    setRevision((n) => n + 1);
    change({ ...value, ...fields });
  };
  const active = value.provider === 'chatgpt' || value.provider === 'endpoint';
  return (
    <fieldset disabled={locked} className="flex flex-col gap-3">
      <legend className="font-semibold">{title}</legend>
      <Field label={`${title} provider`}>
        <Select
          value={value.provider}
          onChange={(e) =>
            patch({
              provider: e.target.value as ModelConnection['provider'],
              api_key: undefined,
              model: e.target.value === 'default' ? '' : value.model,
            })
          }
        >
          {value.role === 'memory' && (
            <option value="default">Use the configured Claude provider</option>
          )}
          {value.role === 'embedding' && <option value="off">No embeddings</option>}
          {value.role !== 'embedding' && <option value="chatgpt">ChatGPT subscription (Codex)</option>}
          <option value="endpoint">OpenAI-compatible endpoint</option>
        </Select>
      </Field>
      {value.provider === 'chatgpt' && <ChatGPTLogin />}
      {value.provider === 'endpoint' && (
        <>
          <Field label="Base URL" help="Include the version path, for example https://example.com/v1.">
            <TextField
              required
              type="url"
              value={value.base_url}
              onChange={(e) => patch({ base_url: e.target.value, api_key: undefined })}
            />
          </Field>
          <Field
            label="API key (optional)"
            help="A blank field keeps the saved key only for the same endpoint. Select Clear to remove it."
          >
            <TextField
              type="password"
              autoComplete="new-password"
              value={value.api_key ?? ''}
              onChange={(e) => patch({ api_key: e.target.value })}
            />
          </Field>
          <button type="button" className="self-start underline" onClick={() => patch({ api_key: '' })}>
            Clear endpoint key
          </button>
        </>
      )}
      {value.provider === 'default' && (
        <Field
          label="Claude memory model"
          help="Leave blank to keep the configured recall, extraction and summary models."
        >
          <TextField value={value.model} onChange={(e) => patch({ model: e.target.value })} />
        </Field>
      )}
      {active && (
        <>
          <Field label="Model ID">
            <TextField required value={value.model} onChange={(e) => patch({ model: e.target.value })} />
          </Field>
          <TestButton
            key={revision}
            label={`Test ${title.toLowerCase()}`}
            disabled={locked || !value.model || (value.provider === 'endpoint' && !value.base_url)}
            run={() => api.testModelConnection(value)}
          />
        </>
      )}
    </fieldset>
  );
}

export function ChatConnectionStep(props: Props) {
  const { step } = props;
  const detail = step.detail as SetupProviderDetail;
  const [backend, setBackend] = useState(detail.chat_backend ?? 'claude');
  const [chat, setChat] = useState<ModelConnection>({
    role: 'chat',
    provider: detail.codex_url ? 'endpoint' : 'chatgpt',
    model: detail.codex_model ?? '',
    base_url: detail.codex_url ?? '',
  });
  const save = useSetupStore((s) => s.save);
  const locked = step.read_only || step.status === 'blocked';
  if (!detail.chat_backend) return <ProviderStep {...props} />;
  return (
    <>
      <Field label="Chat backend">
        <Select disabled={locked} value={backend} onChange={(e) => setBackend(e.target.value)}>
          <option value="claude">Claude</option>
          <option value="codex">Codex (ChatGPT or Responses API)</option>
        </Select>
      </Field>
      {backend === 'claude' ? (
        <ProviderStep {...props} />
      ) : (
        <StepFrame
          step={step}
          heading="Connect a model"
          intro="Choose the model used for conversations."
          readOnly={locked}
          dirty
          onSubmit={() => save('provider', () => api.saveModelConnections([chat]))}
        >
          <ConnectionFields title="Chat" value={chat} change={setChat} locked={locked} />
        </StepFrame>
      )}
    </>
  );
}

export function MemoryConnectionStep(props: Props) {
  const { step } = props;
  const detail = step.detail as SetupMemoryDetail;
  const legacy = detail.embeddings_chosen && !detail.embedding_base_url;
  const [keepLegacy, setKeepLegacy] = useState(legacy);
  const [memory, setMemory] = useState<ModelConnection>({
    role: 'memory',
    provider:
      detail.llm_provider === 'openai'
        ? 'endpoint'
        : detail.llm_provider === 'chatgpt'
          ? 'chatgpt'
          : 'default',
    model: detail.llm_model ?? '',
    base_url: detail.llm_base_url ?? '',
  });
  const [embedding, setEmbedding] = useState<ModelConnection>({
    role: 'embedding',
    provider: detail.embeddings_chosen ? 'endpoint' : 'off',
    model: detail.embed_model,
    base_url: detail.embedding_base_url || 'https://api.openai.com/v1',
  });
  const save = useSetupStore((s) => s.save);
  const locked = step.read_only || step.status === 'blocked';
  if (detail.backend === 'loom' || detail.llm_provider === undefined) return <MemoryStep {...props} />;
  return (
    <StepFrame
      step={step}
      heading="Memory"
      intro="Choose the model that organizes facts and the embedding model used to find them."
      readOnly={locked}
      dirty
      onSubmit={() =>
        save('memory', () => api.saveModelConnections(keepLegacy ? [memory] : [memory, embedding]))
      }
    >
      <ConnectionFields title="Memory model" value={memory} change={setMemory} locked={locked} />
      {legacy && (
        <label>
          <input
            type="checkbox"
            disabled={locked || !!secretManaged(detail.openai_api_key)}
            checked={keepLegacy}
            onChange={(e) => setKeepLegacy(e.target.checked)}
          />{' '}
          Keep the existing OpenAI embedding configuration
        </label>
      )}
      {!keepLegacy && (
        <ConnectionFields title="Embeddings" value={embedding} change={setEmbedding} locked={locked} />
      )}
    </StepFrame>
  );
}
