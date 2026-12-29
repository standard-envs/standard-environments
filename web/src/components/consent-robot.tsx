/** Our own drawing for the consent bar: a robot peeking over its edge with a clipboard. Its colors come from `--robot-*`. */
export function ConsentRobot({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 124 72" width="124" height="72" aria-hidden="true" className={className} fill="none" stroke="var(--robot-line)" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
      {/* The waving arm and its hand. */}
      <path d="M38 64C26 63 19 55 17 43" />
      <path d="M17 43c-5-1-8-6-7-11M17 43c-1-5 0-9 2-13M17 43c2-4 5-6 9-7" />
      <path d="M4 25c1-4 3-7 6-9M29 26c0-3-1-5-3-7" stroke="var(--robot-accent)" />
      {/* Antenna, ears, body and head. */}
      <path d="M57 15V8" />
      <circle cx="57" cy="5.5" r="3" fill="var(--robot-accent)" />
      <path d="M31 29v9M83 29v9" />
      <path d="M41 74V62a8 8 0 0 1 8-8h16a8 8 0 0 1 8 8v12" fill="var(--robot-body)" />
      <rect x="35" y="15" width="44" height="37" rx="12" fill="var(--robot-body)" />
      <rect x="41" y="22" width="32" height="22" rx="8" fill="var(--robot-screen)" />
      <path d="M53 38c2.5 2.5 6.5 2.5 9 0" />
      {/* Eyes looking at the notes. */}
      <circle cx="51" cy="31" r="2.6" fill="var(--robot-accent)" stroke="none" />
      <circle cx="65" cy="31" r="2.6" fill="var(--robot-accent)" stroke="none" />
      {/* The clipboard, with two ticks and a line still to fill in. */}
      <g transform="rotate(9 101 47)">
        <rect x="87" y="28" width="28" height="40" rx="4" fill="var(--robot-paper)" />
        <rect x="95" y="24" width="12" height="7" rx="2.5" fill="var(--robot-body)" />
        <path d="m92 38 2 2 3-4M92 48l2 2 3-4" stroke="var(--robot-accent)" strokeWidth="2" />
        <path d="M101 39h9M101 49h9M92 59h11" strokeWidth="2" />
      </g>
      <path d="M73 66c5 1 10 0 14-3" />
      <circle cx="88" cy="62" r="3.5" fill="var(--robot-body)" />
    </svg>
  );
}
