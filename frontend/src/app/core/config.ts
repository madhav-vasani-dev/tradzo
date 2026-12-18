/**
 * Web Push certificate key (public). Firebase console -> Project settings -> Cloud Messaging ->
 * Web Push certificates -> Generate key pair. While empty, the notifications toggle stays hidden.
 */
export const FCM_VAPID_KEY = 'BD_Xxd4FyVdGslcmEMRLODnwaWCTa1OcJ4_-ZR3IpFflq4woNithbZVFdZsWxcI98g65q0PIZCPVNLAav7VntSY';

/** Base URL of the Python (FastAPI) backend. */
export const BACKEND_BASE_URL = typeof window !== 'undefined' && 
  (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1')
    ? 'http://localhost:8000'
    : 'https://tradzo-backend.duckdns.org';
