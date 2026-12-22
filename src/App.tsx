/**
 * @license
 * SPDX-License-Identifier: Apache-2.0
 */

import { useEffect } from 'react';

export default function App() {
  useEffect(() => {
    window.location.replace('/ui');
  }, []);

  return (
    <main className="min-h-screen flex items-center justify-center bg-stone-50 text-stone-800 p-6">
      <div className="text-center space-y-3">
        <h1 className="text-xl font-semibold">Knowledge SDK Workbench</h1>
        <p className="text-sm text-stone-600">
          Redirecting to{' '}
          <a href="/ui" className="underline text-stone-900">
            /ui
          </a>
          ...
        </p>
      </div>
    </main>
  );
}
