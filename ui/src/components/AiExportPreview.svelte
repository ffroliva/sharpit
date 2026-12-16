<script lang="ts">
  // The "Copy for AI" preview (BootUI 2.8.0 AiExportPreview.vue): the exact document the clipboard receives, what it
  // leaves out, and the copy action. Copying sends nothing; if the browser denies the clipboard it stays selectable.
  import { onDestroy, onMount } from 'svelte';

  let { markdown, omissions, onclose }: { markdown: string; omissions: string[]; onclose: () => void } = $props();
  const uid = $props.id();
  let copied = $state(false);
  let failed = $state(false);
  let status = $state('');
  let area: HTMLTextAreaElement;
  let heading: HTMLHeadingElement;
  let reset: ReturnType<typeof setTimeout> | undefined;

  onMount(() => heading.focus());
  onDestroy(() => clearTimeout(reset));
  async function copy() {
    clearTimeout(reset);
    status = '';
    copied = false;
    failed = false;
    try {
      await navigator.clipboard.writeText(markdown);
      copied = true;
      status = 'Markdown copied to the clipboard.';
      reset = setTimeout(() => (copied = false), 2000);
    } catch {
      failed = true;
      area?.focus(); // gone when Back was pressed while the write was pending
      area?.select();
    }
  }
</script>

<section class="ai-export" aria-labelledby="{uid}-heading">
  <header>
    <h2 id="{uid}-heading" tabindex="-1" bind:this={heading}>Copy for AI</h2>
    <button onclick={copy}>{copied ? 'Copied' : 'Copy Markdown'}</button>
    <button onclick={onclose}>Back</button>
  </header>
  <p class="sm muted">A Markdown document built from what sharpit already shows, ready to paste into an agent. Nothing is sent and no state changes.</p>
  <p class="visually-hidden" role="status" aria-live="polite">{status}</p>
  <h2 class="sm">Left out of this export</h2>
  <ul class="sm">{#each omissions as omission}<li>{omission}</li>{/each}</ul>
  {#if failed}<p class="notice danger" role="alert">The browser blocked clipboard access, so nothing was copied. The document below is selected; copy it manually.</p>{/if}
  <textarea class="mono sm" aria-label="Markdown export preview" readonly spellcheck="false" rows="16" value={markdown} bind:this={area}></textarea>
</section>

<style>
  .ai-export { padding: var(--s3) var(--s4); border-bottom: 1px solid var(--line); }
  header { display: flex; flex-wrap: wrap; gap: var(--s2); align-items: center; }
  h2 { margin: var(--s2) 0 0; font-size: inherit; }
  header h2 { margin: 0 auto 0 0; }
  textarea { width: 100%; margin-top: var(--s2); }
  ul { margin: var(--s1) 0; padding-left: var(--s6); }
</style>
