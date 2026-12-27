// Run only synthetic, offline documents on the hosted Linux worker. Never open a user's browser.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {existsSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';

export const linuxCI=process.env.GITHUB_ACTIONS==='true' && process.platform==='linux';

export function runOfflineChrome(source, viewports){
  assert.ok(linuxCI,'Headless rendering is restricted to the Linux Actions runner');
  const chrome=['/usr/bin/google-chrome','/usr/bin/google-chrome-stable','/usr/bin/chromium',
    '/usr/bin/chromium-browser','/snap/bin/chromium'].find(existsSync);
  assert.ok(chrome,'Preinstalled Chrome or Chromium is required on the Linux Actions runner');
  const dir=mkdtempSync(join(tmpdir(),'synthetic-review-'));
  try {
    const file=join(dir,'review.html');
    writeFileSync(file,source);
    for(const [width,layout] of viewports){
      const output=execFileSync(chrome,['--headless','--no-first-run','--no-default-browser-check',
        '--disable-background-networking','--disable-component-update','--disable-extensions','--disable-sync',
        '--host-resolver-rules=MAP * ~NOTFOUND','--disable-default-apps','--disable-gpu',
        '--user-data-dir='+join(dir,'profile-'+width),'--window-size='+width+',800',
        '--virtual-time-budget=6000','--dump-dom',pathToFileURL(file).href],
        {encoding:'utf8',timeout:30000,stdio:['ignore','pipe','pipe']});
      const receipt=output.match(/<output id="browser-receipt"[^>]*>[^<]*<\/output>/)?.[0];
      assert.equal(receipt,'<output id="browser-receipt" data-status="pass">'+layout+'</output>');
    }
  } finally {
    rmSync(dir,{recursive:true,force:true});
  }
}
