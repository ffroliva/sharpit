<script lang="ts">
  // The "Copy for AI" preview (BootUI 2.7.0 AiExportPreview.vue): the exact document the clipboard receives, what it
  // leaves out, and the copy action. Copying sends nothing; if the browser denies the clipboard it stays selectable.
  import { onMount } from 'svelte';

  let { markdown, omissions, onclose }: { markdown: string; omissions: string[]; onclose: () => void } = $props();
  const uid = $props.id();
  let copied = $state(false);
  let failed = $state(false);
  let status = $state('');
  let area: HTMLTextAreaElement;
  let heading: HTMLHeadingElement;

  onMount(() => heading.focus());
  async function copy() {
    status = '';
    failed = false;
    try {
      await navigator.clipboard.writeText(markdown);
      copied = true;
      status = 'Markdown copied to the clipboard.';
    } catch {
      failed = true;
      area.focus();
      area.select();
    }
  }
</script>

<section class="ai-export" aria-labelledby="{uid}-heading">
  <header>
    <h2 id="{uid}-heading" tabindex="-1" bind:this={heading}>Copy for AI</h2>
    <button class="primary" onclick={copy}>{copied ? 'Copied' : 'Copy Markdown'}</button>
    <button onclick={onclose}>Back</button>
  </header>
  <p class="sm muted">A Markdown document built from what sharpit already shows, ready to paste into an agent. Nothing is sent and no state changes.</p>
  <p class="sr" role="status" aria-live="polite">{status}</p>
  <details class="sm">
    <summary>Left out of this export ({omissions.length})</summary>
    <ul>{#each omissions as omission}<li>{omission}</li>{/each}</ul>
  </details>
  {#if failed}<p class="notice danger" role="alert">The browser blocked clipboard access, so nothing was copied. The document below is selected; copy it manually.</p>{/if}
  <textarea class="mono sm" aria-label="Markdown export preview" readonly rows="16" value={markdown} bind:this={area}></textarea>
</section>

<style>
  .ai-export { padding: var(--s3) var(--s4); border-bottom: 1px solid var(--line); }
  header { display: flex; flex-wrap: wrap; gap: var(--s2); align-items: center; }
  h2 { margin: 0 auto 0 0; font-size: inherit; }
  textarea { width: 100%; margin-top: var(--s2); }
  .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); margin: 0; }
</style>
