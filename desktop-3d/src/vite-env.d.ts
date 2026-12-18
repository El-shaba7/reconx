/// <reference types="vite/client" />

import type { ReconxDesktopBridge } from '../electron/preload';

declare global {
  interface Window {
    reconxDesktop?: ReconxDesktopBridge;
  }
}

export {};
