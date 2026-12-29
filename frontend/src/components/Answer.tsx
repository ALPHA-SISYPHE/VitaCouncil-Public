import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';
import { remarkRanges } from '../markdownRanges';

// Never request remote images or navigate to a URL composed by the model.
// The references panel owns outbound navigation.
export default function Answer({content}: {content: string}) {
  return <Markdown remarkPlugins={[remarkGfm, remarkCjkFriendly, [remarkRanges, content]]} skipHtml
    disallowedElements={['a','img','input','iframe','script','style','form','button']}
    unwrapDisallowed components={{
      table: ({children}) => <div className="table-scroll" role="region" aria-label="回复表格" tabIndex={0}><table>{children}</table></div>,
    }}>{content}</Markdown>;
}
