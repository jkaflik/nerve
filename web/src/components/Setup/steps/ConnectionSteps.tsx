import { useEffect, useState } from 'react';
import {
  api,
  type ConnectionModels,
  type ModelConnection,
  type SetupMemoryDetail,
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
import { ChoiceCards, type Choice } from '../ChoiceCards';
import { CHATGPT_SUBSCRIPTION_CARD } from '../copy';
import { Notice } from '../Notice';
import { Cloud, Monitor, Sparkles } from '../../ui/icons';

type Props = { step: SetupStep; state: SetupState };

function ChatGPTLogin({ onSignedIn }: { onSignedIn: () => void }) {
  const [login, setLogin] = useState<Awaited<ReturnType<typeof api.startCodexLogin>>>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const start = async () => {
    setBusy(true);
    setError('');
    try {
      const result = await api.startCodexLogin();
      setLogin(result);
      if (result.signed_in) onSignedIn();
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
        {busy ? 'Checking…' : login?.code ? 'Check sign-in' : 'Sign in with ChatGPT'}
      </Button>
      {error && <Notice tone="error">{error}</Notice>}
      {login?.code && (
        <Notice>
          Open{' '}
          <a className="underline" href={login.url} target="_blank" rel="noreferrer">
            OpenAI device authorization
          </a>{' '}
          and enter <code>{login.code}</code>. Then check sign-in.
        </Notice>
      )}
    </div>
  );
}

const subscriptionCard = { ...CHATGPT_SUBSCRIPTION_CARD, icon: <Sparkles size={16} /> };
const memoryChoices: Choice<ModelConnection['provider']>[] = [
  {
    value: 'default',
    title: 'Configured Claude provider',
    description: 'Use the Claude connection already on this server.',
    icon: <Monitor size={16} />,
  },
  subscriptionCard,
  {
    value: 'endpoint',
    title: 'Custom endpoint',
    description: 'Use a model that supports Chat Completions.',
    icon: <Cloud size={16} />,
  },
];
const embeddingChoices: Choice<ModelConnection['provider']>[] = [
  {
    value: 'off',
    title: 'No embeddings',
    description: 'Let the memory model rank facts.',
    icon: <Monitor size={16} />,
  },
  {
    ...subscriptionCard,
    description: 'Use the same Codex sign-in to generate embeddings directly with OpenAI.',
  },
  {
    value: 'endpoint',
    title: 'Embedding endpoint',
    description: 'Find related facts using vector search.',
    icon: <Cloud size={16} />,
  },
];

function ConnectionModelPicker({
  role,
  provider,
  model,
  base_url,
  api_key,
  onChange,
  locked,
}: ModelConnection & {
  onChange: (model: string) => void;
  locked: boolean;
}) {
  const [subscription, setSubscription] = useState<ConnectionModels>();
  const [loginRevision, setLoginRevision] = useState(0);
  const [endpoint, setEndpoint] = useState<{ url: string; key?: string; result: ConnectionModels }>();
  const [loadingEndpoint, setLoadingEndpoint] = useState(false);
  const [custom, setCustom] = useState(false);

  useEffect(() => {
    if (provider !== 'chatgpt' || locked) return;
    const request = new AbortController();
    void api
      .connectionModels({ role, provider, model: '', base_url: '' }, request.signal)
      .then((result) => {
        if (!request.signal.aborted) setSubscription(result);
      })
      .catch(() => {
        if (!request.signal.aborted) setSubscription({ models: [], unavailable: true });
      });
    return () => request.abort();
  }, [provider, role, locked, loginRevision]);

  const loadEndpoint = async () => {
    setLoadingEndpoint(true);
    let result: ConnectionModels;
    try {
      result = await api.connectionModels({ role, provider, model: '', base_url, api_key });
    } catch {
      result = { models: [], unavailable: true };
    } finally {
      setLoadingEndpoint(false);
    }
    setEndpoint({ url: base_url, key: api_key, result });
    if (result.models.length) setCustom(false);
  };

  const endpointResult =
    endpoint?.url === base_url && endpoint?.key === api_key ? endpoint.result : undefined;
  const result = provider === 'chatgpt' ? subscription : endpointResult;
  const models = result?.models ?? [];
  const options = models.map(({ id, label }) => ({ value: id, label }));
  if (model && !options.some((option) => option.value === model)) {
    options.push({ value: model, label: `${model} · current selection` });
  }
  const isSubscription = provider === 'chatgpt';
  const waitingForLogin = isSubscription && !subscription?.signed_in && !locked;

  return (
    <>
      {waitingForLogin &&
        (subscription ? (
          <ChatGPTLogin
            onSignedIn={() => {
              setSubscription(undefined);
              setLoginRevision((n) => n + 1);
            }}
          />
        ) : (
          <p role="status" className="text-sm text-text-muted">
            Checking ChatGPT sign-in…
          </p>
        ))}
      {isSubscription && subscription?.signed_in && <Notice>Signed in to ChatGPT</Notice>}
      <div className="flex flex-col gap-3 rounded-lg border border-border bg-surface-raised p-3">
        {provider === 'endpoint' && !locked && (
          <div>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={loadingEndpoint || !base_url.trim()}
              onClick={() => void loadEndpoint()}
            >
              {loadingEndpoint
                ? 'Loading models…'
                : endpointResult
                  ? 'Refresh model list'
                  : 'Load models'}
            </Button>
          </div>
        )}
        {(result?.unavailable || (result && result.signed_in !== false && !models.length)) && (
          <p role="status" className="text-sm text-text-muted">
            No models could be listed. Enter a model ID below.
          </p>
        )}
        {models.length > 0 && !custom ? (
          <Field label="Model">
            <Select
              value={model}
              options={options}
              emptyLabel="Choose a model"
              required
              onChange={(e) => onChange(e.target.value)}
            />
          </Field>
        ) : (
          <Field
            label="Model ID"
            help={waitingForLogin ? 'Sign in to see available models, or enter a model ID.' : undefined}
          >
            <TextField required value={model} onChange={(e) => onChange(e.target.value)} />
          </Field>
        )}
        {!!models.length && !locked && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="self-start"
            onClick={() => setCustom((current) => !current)}
          >
            {custom ? 'Choose from model list' : 'Enter a custom model ID'}
          </Button>
        )}
      </div>
    </>
  );
}

export function ConnectionFields({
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
      <legend className={value.role === 'chat' ? 'sr-only' : 'mb-2 text-sm font-semibold text-text'}>
        {title}
      </legend>
      {value.role !== 'chat' && (
        <ChoiceCards
          label={`${title} provider`}
          columns={2}
          disabled={locked}
          value={value.provider}
          options={value.role === 'embedding' ? embeddingChoices : memoryChoices}
          onChange={(provider) => {
            if (provider !== value.provider) {
              patch({ provider, api_key: undefined, model: provider === 'default' ? '' : value.model });
            }
          }}
        />
      )}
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
          <details className="text-sm">
            <summary className="cursor-pointer text-text-muted">
              Endpoint authentication (optional)
            </summary>
            <div className="mt-2 flex flex-col items-start gap-2">
              <Field
                label="API key (optional)"
                help="A blank field keeps the saved key only for the same endpoint. Select Clear to remove it."
              >
                <TextField
                  type="password"
                  autoComplete="new-password"
                  value={value.api_key ?? ''}
                  onChange={(e) => patch({ api_key: e.target.value || undefined })}
                />
              </Field>
              <Button
                type="button"
                variant="link"
                size="sm"
                onClick={() => patch({ api_key: value.api_key === '' ? undefined : '' })}
              >
                {value.api_key === '' ? 'Undo key removal' : 'Clear endpoint key'}
              </Button>
              {value.api_key === '' && (
                <p role="status">The endpoint key will be removed when you save.</p>
              )}
            </div>
          </details>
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
          <ConnectionModelPicker
            key={value.provider}
            {...value}
            locked={locked}
            onChange={(model) => patch({ model })}
          />
          <TestButton
            key={revision}
            label={value.role === 'chat' ? 'Test connection' : `Test ${title.toLowerCase()}`}
            disabled={locked || !value.model || (value.provider === 'endpoint' && !value.base_url)}
            run={() => api.testModelConnection(value)}
          />
        </>
      )}
    </fieldset>
  );
}

export function MemoryConnectionStep(props: Props) {
  const { step } = props;
  const detail = step.detail as SetupMemoryDetail;
  const legacy =
    detail.embeddings_chosen && detail.embedding_provider !== 'chatgpt' && !detail.embedding_base_url;
  const [edited, setEdited] = useState(false);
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
    provider: detail.embeddings_chosen
      ? detail.embedding_provider === 'chatgpt'
        ? 'chatgpt'
        : 'endpoint'
      : 'off',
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
      dirty={edited}
      onSubmit={() =>
        save('memory', () => api.saveModelConnections(keepLegacy ? [memory] : [memory, embedding]))
      }
    >
      <ConnectionFields
        title="Memory model"
        value={memory}
        change={(next) => {
          setEdited(true);
          setMemory(next);
        }}
        locked={locked}
      />
      {legacy && (
        <label>
          <input
            type="checkbox"
            disabled={locked || !!secretManaged(detail.openai_api_key)}
            checked={keepLegacy}
            onChange={(e) => {
              setEdited(true);
              setKeepLegacy(e.target.checked);
            }}
          />{' '}
          Keep the existing OpenAI embedding configuration
        </label>
      )}
      {!keepLegacy && (
        <ConnectionFields
          title="Embeddings"
          value={embedding}
          change={(next) => {
            setEdited(true);
            setEmbedding(next);
          }}
          locked={locked}
        />
      )}
    </StepFrame>
  );
}
