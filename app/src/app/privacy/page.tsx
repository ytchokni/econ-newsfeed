import type { Metadata } from "next";
import Link from "next/link";
import { ContactAddress, LegalPage, LegalSection, RemovalLink } from "@/components/LegalPage";
import { genericRemovalMailto } from "@/lib/removal";
import { getContactEmail, ownerAddressLines, PRIVACY_LAST_UPDATED, SITE_OWNER } from "@/lib/site-info";

// Rendered per request so the strict nonce-based CSP applies (see lib/csp.ts).
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Privacy — Econ Newsfeed",
  description: "Datenschutzerklärung: what Econ Newsfeed processes, why, and your rights.",
};

const list = "list-disc pl-6 space-y-1.5";

export default function PrivacyPage() {
  const email = getContactEmail();
  const removal = genericRemovalMailto(email);
  return (
    <LegalPage title="Privacy policy (Datenschutzerklärung)">
      <p className="text-sm text-[var(--text-muted)]">Last updated {PRIVACY_LAST_UPDATED}</p>

      <LegalSection title="1. Who is responsible">
        <p>
          The controller under the GDPR is{" "}
          {[SITE_OWNER.name, ...ownerAddressLines()].join(", ")}.
          {email && (
            <>
              {" "}Email: <ContactAddress email={email} />.
            </>
          )}{" "}
          See
          also the <Link href="/contact" className="text-[var(--link)] hover:underline">Impressum</Link>.
        </p>
      </LegalSection>

      <LegalSection id="researchers" title="2. Researchers listed on Econ Newsfeed">
        <p>
          Econ Newsfeed tracks economists&rsquo; personal and departmental websites and shows new
          and updated papers in a chronological feed. For each listed researcher we process:
        </p>
        <ul className={list}>
          <li>name, position, affiliation and the short biography from their website;</li>
          <li>the addresses of their website pages, and cached copies of those pages, used to detect changes;</li>
          <li>their publications and working papers as listed there (title, co-authors, status, venue, year, links), and the history of changes to them. We use that history to detect what is new. The feed shows each paper once, as it is now, with the date we noticed its latest update; earlier updates and their dates are not shown, and the pages of papers and researchers carry no such dates;</li>
          <li>bibliographic metadata about those papers from OpenAlex and Crossref (DOI, abstract, co-authors);</li>
          <li>research fields (JEL codes) assigned automatically from the biography and papers.</li>
        </ul>
        <p>
          <strong>Sources:</strong> the researcher&rsquo;s own public web pages, public economics
          department and job-market directories, web search results used to find personal
          websites, OpenAlex and Crossref, and working-paper announcement newsletters.
        </p>
        <p>
          <strong>Legal basis:</strong> legitimate interests (Art. 6(1)(f) GDPR). Researchers
          publish this information so their work can be found; Econ Newsfeed makes new academic
          work easier to follow. We only use information researchers have made public about their
          professional work.
        </p>
        <p>
          <strong>Your right to object (Art. 21 GDPR):</strong> you can object at any time.{" "}
          <RemovalLink href={removal}>Request removal by email</RemovalLink>, or use the
          &ldquo;Researchers: request removal&rdquo; link at the bottom of any page. We then delete your profile,
          the cached copies of your pages and the papers that only you are listed for, stop
          crawling your website, and keep a minimal record (one-way hashes of your name and page
          addresses) so that you are not added again. Papers you co-authored with another listed
          researcher stay on that researcher&rsquo;s profile with their usual author list and
          file links, but without a link to your profile or your pages. Site owners
          can also block our crawler (<code>EconNewsfeedBot</code>) in <code>robots.txt</code>.
        </p>
      </LegalSection>

      <LegalSection title="3. Accounts, follows and the weekly digest">
        <p>
          You can sign in with Google, or with a one-time code sent to your email address, to
          follow researchers, track papers and receive a weekly email digest. We process your
          email address, for Google sign-in also your name, Google account ID and profile
          picture link (from Google), the researchers you follow, the papers you track, your
          digest setting and when you last chose it, and which feed items were already sent to
          you. The papers you track are visible only to you. If you import papers from a BibTeX
          file, your browser removes abstracts, notes and file paths before sending the entries
          to find them (a file in a layout it does not recognise is sent as it is), and we do
          not keep the file.
        </p>
        <p>
          <strong>Weekly digest:</strong> for accounts created from 16 December 2026 the digest
          is off unless you ask for it: after you create an account we ask whether you want it,
          and the box starts unchecked. Accounts created before then keep their earlier setting,
          which was on by default. Whenever your account was created, you can turn the digest off
          at any time. If a digest cannot be delivered to your address (it does not exist) or you
          mark one as spam, Resend tells us; we then turn your digest off and keep your address on
          a list of addresses the digest is not sent to (Art. 6(1)(f) GDPR: not mailing people who
          cannot or do not want to receive it). Turning the digest on again after marking one as
          spam removes your address from that list.
        </p>
        <p>
          <strong>Email sign-in:</strong> we send a 6-digit code to your address through Resend.
          Sign-in codes are stored only as a one-way hash, are valid for 10 minutes and work
          once. Each code record, including the email address it was sent to, is deleted within
          about a day.
        </p>
        <p>
          <strong>Signing out:</strong> when you sign out, we store a random identifier of that
          sign-in with your account so it cannot be used again, and delete it after about 13
          months. &ldquo;Sign out of all devices&rdquo; in your settings stores the time you
          used it with your account.
        </p>
        <p>
          <strong>Legal basis:</strong> for your account, follows and tracked papers, providing the service you
          signed up for (Art. 6(1)(b) GDPR); for the weekly digest, if you asked for it, your
          consent (Art. 6(1)(a) GDPR), otherwise for accounts created before 16 December 2026
          sending you the digest that came with your account (Art. 6(1)(b) GDPR). You can stop it
          at any time, with effect for the future, in your{" "}
          <Link href="/settings" className="text-[var(--link)] hover:underline">email preferences</Link>{" "}
          or with the unsubscribe link in every digest. To delete your account, email us.
        </p>
        <p>
          <strong>Cookies:</strong> we only set cookies needed to keep you signed in (and, for
          administrators, an admin session) (§ 25(2) no. 2 TDDDG). The sign-in cookie lasts
          until you close your browser and expires after 12 hours without a visit; if you tick
          &ldquo;Remember me&rdquo;, it lasts 30 days from your last visit. Either way you must
          sign in again a year after you signed in, and signing out deletes it at once. While
          you sign in with Google, a cookie keeps your &ldquo;Remember me&rdquo; choice for at
          most 10 minutes. If you answer the digest
          question with &ldquo;Not now&rdquo;, your browser&rsquo;s session storage remembers that
          until you close the tab, so we don&rsquo;t ask again on every page. There are no
          advertising or tracking cookies; the visitor statistics below use none.
        </p>
      </LegalSection>

      <LegalSection title="4. Server logs">
        <p>
          When you visit the site, our hosting provider processes your IP address, browser
          information and the requested page to deliver the site and keep it secure (Art. 6(1)(f)
          GDPR).
        </p>
      </LegalSection>

      <LegalSection id="statistics" title="5. Visitor statistics">
        <p>
          We count page views with GoatCounter, open-source software that runs on our own server
          at Hetzner in Germany. No data is passed to Google or any other analytics or
          advertising company.
        </p>
        <p>
          For each page you open, the site sends the page address (without anything after
          the &ldquo;?&rdquo;), the page title and, for the first page of a visit, the address
          of the page that linked to us. From the request, GoatCounter determines your browser,
          operating system and country (for visitors from the USA, Russia and China also the
          region). It stores only counts: how often each page was viewed per hour, and totals
          per referring site, browser, operating system and country or region. It
          keeps no record of individual page views, and your IP address is not stored with
          these counts.
        </p>
        <p>
          So that a reload or a second page is not counted as a new visit, GoatCounter links
          your IP address and browser identification (user agent) to a random visit
          identifier. This link is kept in the server&rsquo;s memory and deleted 8 hours after
          your last page view. If the counter is restarted in the meantime, it is held in the
          counter&rsquo;s database until it runs again and then removed; it is never included in
          backups. Requests that GoatCounter recognises as coming from bots are not counted;
          they are logged with the page, the time and the user agent, and deleted after 30
          days.
        </p>
        <p>
          No cookies or similar storage are used, and nothing else is read from your device.
          If your browser sends a Do Not Track or Global Privacy Control signal, nothing is
          counted. Pages of the administration area are never counted.
        </p>
        <p>
          <strong>Legal basis:</strong> legitimate interests (Art. 6(1)(f) GDPR) in knowing
          which pages are read and how visitors find the site, so we can improve it. You can
          object at any time (Art. 21 GDPR), for example by turning on Global Privacy Control
          in your browser.
        </p>
      </LegalSection>

      <LegalSection title="6. Service providers (processors)">
        <ul className={list}>
          <li><strong>Hetzner Online GmbH</strong> (Germany): hosts the website, the backend, the database, the visitor statistics and backups.</li>
          <li><strong>Resend</strong> (USA): delivers the weekly digest emails and sign-in codes.</li>
          <li><strong>Google</strong> (USA/EU): Google sign-in; Google AI Studio (Gemini) reads the text of researchers&rsquo; pages to extract publication lists; Gmail receives working-paper newsletters.</li>
          <li><strong>OpenAlex</strong> (OurResearch, USA) and <strong>Crossref</strong>: lookups of paper titles, DOIs and author identifiers. No data about site users is sent.</li>
          <li><strong>Searlo</strong>: web search for researchers&rsquo; websites (researcher name and affiliation).</li>
          <li><strong>OpenAI</strong> (USA): read the text of researchers&rsquo; pages to extract publication lists and write short researcher bios (a one-off catch-up in December 2026); optional automated quality checks of feed entries (paper titles and changes).</li>
        </ul>
        <p>
          Transfers to the USA rely on the EU-U.S. Data Privacy Framework or the EU Standard
          Contractual Clauses.
        </p>
      </LegalSection>

      <LegalSection title="7. How long we keep data">
        <ul className={list}>
          <li>Accounts, follows, tracked papers and digest settings: until you ask us to delete your account.</li>
          <li>Email sign-in codes: about a day (stored as hashes only).</li>
          <li>Addresses the digest is not sent to: after a spam mark, until you turn the digest on again; undeliverable addresses, until you ask us to remove them.</li>
          <li>Visitor statistics: counts per page, hour, referring site, browser, operating system and country or region, kept for as long as the site runs; the link between IP address, user agent and visit identifier, 8 hours after the last page view; bot requests, 30 days.</li>
          <li>Researcher profiles and papers: while the researcher is listed; deleted on objection as described above.</li>
          <li>Cached website copies: the latest copy and its change history, deleted with the profile.</li>
          <li>Backups: daily database backups; only the newest three are kept, so deleted data disappears from backups within a few days.</li>
        </ul>
      </LegalSection>

      <LegalSection title="8. Your rights">
        <p>
          You have the right to access (Art. 15 GDPR), rectification (Art. 16), erasure (Art. 17),
          restriction of processing (Art. 18), data portability (Art. 20) and to object
          (Art. 21).{" "}
          {email ? (
            <>Email <ContactAddress email={email} /> to exercise them.</>
          ) : (
            <>
              Use the contact details on the{" "}
              <Link href="/contact" className="text-[var(--link)] hover:underline">contact page</Link>{" "}
              to exercise them.
            </>
          )}{" "}
          You can also complain
          to a data protection supervisory authority (Art. 77), in particular in the EU member
          state where you live or work or where you believe the infringement took place.
        </p>
        <p>
          We do not make automated decisions with legal or similarly significant effects about
          anyone (Art. 22). Automated tools only extract and classify publicly listed papers.
        </p>
      </LegalSection>
    </LegalPage>
  );
}
