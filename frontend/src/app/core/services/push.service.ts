import { Injectable, inject, signal } from '@angular/core';
import { FirebaseApp } from '@angular/fire/app';
import { Auth } from '@angular/fire/auth';
import { MessageService } from 'primeng/api';
import { deleteToken, getMessaging, getToken, isSupported, onMessage, Messaging } from 'firebase/messaging';
import { BACKEND_BASE_URL as API_BASE, FCM_VAPID_KEY } from '../config';
import { AuthService } from './auth.service';

export interface PushPrefs { trades: boolean; alerts: boolean; admin: boolean; }

// The app is served under a sub-path on GitHub Pages (/tradzo/), so resolve against <base href>.
const SW_URL = new URL('firebase-messaging-sw.js', document.baseURI).pathname;
const SW_SCOPE = new URL('firebase-cloud-messaging-push-scope', document.baseURI).pathname;
const TOKEN_KEY = 'tradzo.fcmToken';

/**
 * Web push via Firebase Cloud Messaging.
 *  - The browser permission prompt only ever fires from `enable()` (a button click).
 *  - Once granted, the token is silently re-registered at each sign-in, so it follows the account.
 *  - The backend owns token storage (pushTokens collection is not writable from the client).
 */
@Injectable({ providedIn: 'root' })
export class PushService {
  private app = inject(FirebaseApp);
  private auth = inject(Auth);
  private authService = inject(AuthService);
  private toast = inject(MessageService, { optional: true });

  /** Browser can do web push AND a VAPID key is configured. */
  readonly supported = signal(false);
  readonly permission = signal<NotificationPermission>('default');
  readonly enabled = signal(false);
  readonly busy = signal(false);
  readonly prefs = signal<PushPrefs>({ trades: true, alerts: true, admin: true });

  private messaging: Messaging | null = null;
  private lastUid: string | null = null;

  constructor() {
    void this.init();
  }

  private async init(): Promise<void> {
    if (typeof window === 'undefined' || !('Notification' in window) || !('serviceWorker' in navigator)) return;
    if (!FCM_VAPID_KEY || !(await isSupported().catch(() => false))) return;
    this.messaging = getMessaging(this.app);
    this.supported.set(true);
    this.permission.set(Notification.permission);

    // Foreground messages: the browser shows nothing when the tab is focused, so show a toast.
    onMessage(this.messaging, (msg) => {
      this.toast?.add({
        severity: 'info',
        summary: msg.notification?.title ?? 'Tradzo',
        detail: msg.notification?.body ?? '',
        life: 8000,
      });
    });

    this.authService.currentUser$.subscribe((user) => {
      const uid = user?.uid ?? null;
      if (uid && uid !== this.lastUid && Notification.permission === 'granted') {
        void this.register(true);
      }
      if (!uid) this.enabled.set(false);
      this.lastUid = uid;
    });
  }

  /** Ask for permission (call from a click), get a token and register it. */
  async enable(): Promise<boolean> {
    if (!this.supported() || this.busy()) return false;
    this.busy.set(true);
    try {
      const result = await Notification.requestPermission();
      this.permission.set(result);
      if (result !== 'granted') {
        this.toast?.add({ severity: 'warn', summary: 'Notifications blocked',
          detail: 'Allow notifications for this site in your browser settings, then try again.' });
        return false;
      }
      return await this.register(false);
    } finally {
      this.busy.set(false);
    }
  }

  async disable(): Promise<void> {
    if (!this.messaging) return;
    this.busy.set(true);
    try {
      await this.unregisterCurrent();
      await deleteToken(this.messaging).catch(() => false);
      localStorage.removeItem(TOKEN_KEY);
      this.enabled.set(false);
    } finally {
      this.busy.set(false);
    }
  }

  /** Called before sign-out so the previous account stops receiving pushes on this device. */
  async unregisterCurrent(): Promise<void> {
    const token = this.storedToken();
    if (!token) return;
    await this.call('POST', '/notifications/unregister', { token }).catch(() => undefined);
  }

  async sendTest(): Promise<void> {
    try {
      await this.call('POST', '/notifications/test');
    } catch (e) {
      this.toast?.add({ severity: 'error', summary: 'Test failed', detail: (e as Error).message });
    }
  }

  async loadPrefs(): Promise<void> {
    try {
      this.prefs.set(await this.call('GET', '/notifications/prefs') as PushPrefs);
    } catch { /* keep defaults */ }
  }

  async setPref(key: keyof PushPrefs, value: boolean): Promise<void> {
    const before = this.prefs();
    this.prefs.set({ ...before, [key]: value });
    try {
      this.prefs.set(await this.call('PUT', '/notifications/prefs', { [key]: value }) as PushPrefs);
    } catch {
      this.prefs.set(before);
    }
  }

  private storedToken(): string | null {
    try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
  }

  private async register(silent: boolean): Promise<boolean> {
    if (!this.messaging || !this.auth.currentUser) return false;
    try {
      const reg = await navigator.serviceWorker.register(SW_URL, { scope: SW_SCOPE });
      const token = await getToken(this.messaging, { vapidKey: FCM_VAPID_KEY, serviceWorkerRegistration: reg });
      if (!token) return false;
      await this.call('POST', '/notifications/register', { token, platform: 'web' });
      try { localStorage.setItem(TOKEN_KEY, token); } catch { /* private mode */ }
      this.enabled.set(true);
      void this.loadPrefs();
      return true;
    } catch (e) {
      if (!silent) {
        this.toast?.add({ severity: 'error', summary: 'Could not enable notifications', detail: (e as Error).message });
      }
      return false;
    }
  }

  private async call(method: string, path: string, body?: unknown): Promise<unknown> {
    const idToken = await this.auth.currentUser?.getIdToken();
    const res = await fetch(`${API_BASE}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${idToken}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch { /* not json */ }
      throw new Error(detail);
    }
    return res.json();
  }
}
