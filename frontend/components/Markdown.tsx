import ReactMarkdown, { type Components } from "react-markdown";

// Model-written text: raw HTML is dropped (skipHtml), and react-markdown's default
// URL transform already strips javascript: and other unsafe link targets.
const COMPONENTS: Components = {
  a: ({ href, title, children }) => (
    <a href={href} title={title} target="_blank" rel="noopener noreferrer nofollow" className="link">
      {children}
    </a>
  ),
  // Not loaded: a model-written image URL could carry data out of the page.
  img: ({ alt }) => <span>{alt ? `[image: ${alt}]` : "[image]"}</span>,
};

export default function Markdown({ children }: { children: string }) {
  return (
    <div className="report">
      <ReactMarkdown skipHtml components={COMPONENTS}>
        {children}
      </ReactMarkdown>
    </div>
  );
}
