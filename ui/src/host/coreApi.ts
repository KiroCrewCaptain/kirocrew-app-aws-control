/**
 * The Kiro Crew surface the page reads beyond its own routes: the paid-service
 * consent card's three calls on Kiro Crew's own `/api/aws/consent`.
 *
 * The built-in page called that route as dashboard code. An installed page may call
 * only the paths its manifest declares, so the manifest declares this one by its exact
 * entry (`=/api/aws/consent`), as the built-in's wheel copy does. The route answers the
 * dashboard owner alone and refuses every app token: the owner check, the account
 * echo a confirmation must match, the drift check and the keystone write are the
 * host's, and the app's backend gains no reach from the entry.
 *
 * The route serves every paid service the host gates, and a manifest entry cannot
 * name a query value. So the card asks only for the two this app gates, `s3` for the
 * drive and `ce` for the bill, as the built-in page did; for any other service it
 * sends nothing and rejects with a 400 `unknown_service` refusal.
 */
import type { AwsConsentStatus } from './consentTypes'

export type { AwsConsentStatus }

const CONSENT = '/api/aws/consent'
// The services the card reads, confirms and withdraws; see the comment above.
const APP_SERVICES: ReadonlySet<string> = new Set(['s3', 'ce'])

async function json<T>(res: Response): Promise<T> {
  const text = await res.text()
  let body: unknown = {}
  try {
    body = text ? JSON.parse(text) : {}
  } catch {
    body = {}
  }
  if (!res.ok) {
    const reported = body && typeof body === 'object' ? (body as { error?: unknown }).error : undefined
    const message = typeof reported === 'string' && reported ? reported : `HTTP ${res.status}`
    const err = new Error(message) as Error & { status?: number; body?: unknown }
    err.status = res.status
    err.body = body
    throw err
  }
  return body as T
}

function send(method: string, url: string, body?: unknown): Promise<Response> {
  return fetch(url, {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

function refused<T>(): Promise<T> {
  const err = new Error('aws-control confirms only the s3 and ce services') as Error & {
    status?: number
    body?: unknown
  }
  err.status = 400
  err.body = { error: err.message, code: 'unknown_service' }
  return Promise.reject(err)
}

export const api = {
  awsConsent: (service: string, target?: { profile: string; region: string }) =>
    APP_SERVICES.has(service)
      ? send(
          'GET',
          `${CONSENT}?service=${encodeURIComponent(service)}` +
            (target && typeof target.profile === 'string' && typeof target.region === 'string'
              ? `&profile=${encodeURIComponent(target.profile)}&region=${encodeURIComponent(target.region)}`
              : ''),
        ).then((res) => json<AwsConsentStatus>(res))
      : refused<AwsConsentStatus>(),
  grantAwsConsent: (
    service: string,
    shown: { profile: string; region: string; account: string },
    target?: { profile: string; region: string },
  ) =>
    APP_SERVICES.has(service)
      ? send('POST', CONSENT, {
          service,
          // Echo back exactly what was on screen. The host rejects a mismatch, so a
          // confirmation can only ever apply to the account the operator read.
          expectedProfile: shown.profile,
          expectedRegion: shown.region,
          expectedAccount: shown.account,
          ...(target ? { targetProfile: target.profile, targetRegion: target.region } : {}),
        }).then((res) =>
          json<{ ok?: boolean; error?: string; code?: string; identityDetail?: string }>(res),
        )
      : refused<{ ok?: boolean; error?: string; code?: string; identityDetail?: string }>(),
  revokeAwsConsent: (service: string) =>
    APP_SERVICES.has(service)
      ? send('DELETE', `${CONSENT}?service=${encodeURIComponent(service)}`).then((res) =>
          json<{ ok?: boolean; removed?: boolean }>(res),
        )
      : refused<{ ok?: boolean; removed?: boolean }>(),
}
