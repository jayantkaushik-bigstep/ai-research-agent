import SvgIcon, { type SvgIconProps } from "@mui/material/SvgIcon";

// A few small icons drawn here, so the app needs no icon package.

export const SendIcon = (props: SvgIconProps) => (
  <SvgIcon {...props}>
    <path d="M12 4l-6.5 6.5 1.4 1.4L11 7.8V20h2V7.8l4.1 4.1 1.4-1.4z" />
  </SvgIcon>
);

export const PlusIcon = (props: SvgIconProps) => (
  <SvgIcon {...props}>
    <path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6z" />
  </SvgIcon>
);

export const MenuIcon = (props: SvgIconProps) => (
  <SvgIcon {...props}>
    <path d="M3 6h18v2H3zm0 5h18v2H3zm0 5h18v2H3z" />
  </SvgIcon>
);

export const SparkIcon = (props: SvgIconProps) => (
  <SvgIcon {...props}>
    <path d="M12 2l1.9 6.1L20 10l-6.1 1.9L12 18l-1.9-6.1L4 10l6.1-1.9zM19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9z" />
  </SvgIcon>
);

export const TrashIcon = (props: SvgIconProps) => (
  <SvgIcon {...props}>
    <path d="M6 19a2 2 0 002 2h8a2 2 0 002-2V7H6zM19 4h-3.5l-1-1h-5l-1 1H5v2h14z" />
  </SvgIcon>
);
