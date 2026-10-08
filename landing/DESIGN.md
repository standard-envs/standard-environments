---
name: General Environments public landing
description: Coming soon teaser using the established landing identity
colors:
  ink: "#061121"
  paper: "#eff4f4"
  muted: "#bdcbd4"
  blue: "#9cd8f2"
  lime: "#bfdb86"
  rule: "#284256"
  illustration-border: "#52768b"
typography:
  display:
    fontFamily: '"Avenir Next", Avenir, "Segoe UI", sans-serif'
    fontSize: "clamp(32px, 3.4vw, 50px)"
    fontWeight: 650
    lineHeight: 1.08
    letterSpacing: "-.035em"
  body:
    fontFamily: '"Avenir Next", Avenir, "Segoe UI", sans-serif'
    fontSize: "16px"
    lineHeight: 1.5
rounded:
  illustration: "8px"
  evaluation: "14px"
---

# Public landing design

## Overview

This documents the public teaser in [index.html](public/index.html) and [styles.css](public/styles.css). It extends the existing landing palette and typography; application styles remain separate.

The tokens and layout descriptions below were checked against source. Rendered appearance and responsive usability have not been verified through automated browser checks.

## Colors

Blue identifies the community heading, line illustrations and evaluation connectors; lime identifies the workflow heading, selected illustration strokes and keyboard focus. Pale paper text and muted supporting copy sit on a navy ink ground. Fine rules separate sections; the brighter illustration border outlines artwork frames and loop steps.

## Typography

Avenir and its system fallbacks carry all copy. The two-line display heading leads into section headings (25–32px, weight 650), row titles (18px, weight 600), and supporting copy capped at 65ch. Intro copy is 18px; loop descriptions are 14px. No font files are loaded.

## Layout

A centered container (maximum 1536px) has fluid horizontal padding (24–80px). A slim header and left-aligned introduction precede two equal editorial columns, each with three illustrated rows. Blue and lime curves converge toward a wide evaluation panel containing three linked steps and a return line.

At 1150px and below, column spacing and illustrations shrink. At 850px, navigation moves to a separate row, the two paths stack, the divider becomes horizontal, and the footer stacks. At 520px, the evaluation steps stack with downward arrows and smaller illustrations. Artwork fades from 85% opacity to 40%, then 20%, across these layouts.

## Borders and artwork

The page has no shadows or animation. Thin borders and a masked landscape image provide separation and depth. The landscape sits behind the evaluation content, cropped to the right and faded toward the text.

## Shapes

Illustration frames and loop steps share gently rounded corners. The evaluation enclosure uses the larger radius. Curved connecting rules and arrowheads express convergence and repetition without enclosing the editorial columns in cards.

## Components

The header keeps “Coming soon” visible beside the brand. Navigation links target the community and workflow sections; developer sign-in remains a separate destination. Hover turns links blue and underlines them; keyboard focus uses a lime outline (2px, offset 5px). A focus-revealed skip link targets the main content.

Line icons and the landscape are decorative: the SVG wrappers are hidden from assistive technology and the image has empty alt text. Preserve the existing landscape asset and its provenance; it illustrates the offering and is not evidence of product results.

The ordered evaluation loop reads Evaluate, Analyze, Improve, followed by reviewed changes and re-evaluation. The teaser describes planned services for individuals, teams and businesses; it does not establish shipped scheduling, case-update automation or autonomous self-improvement.

## Usage

- Do preserve equal prominence for community participation and bespoke services.
- Do retain the landing artwork, Avenir family and navy, blue and lime identity.
- Do keep the Coming soon status and review-before-adoption meaning explicit.
- Don't substitute application theme tokens or imply the artwork is a product screenshot.
