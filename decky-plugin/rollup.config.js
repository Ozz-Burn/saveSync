import commonjs from "@rollup/plugin-commonjs";
import json from "@rollup/plugin-json";
import { nodeResolve } from "@rollup/plugin-node-resolve";
import replace from "@rollup/plugin-replace";
import typescript from "@rollup/plugin-typescript";

export default {
  input: "src/index.tsx",
  plugins: [
    commonjs(),
    nodeResolve({ browser: true }),
    typescript(),
    json(),
    replace({
      preventAssignment: false,
      "process.env.NODE_ENV": JSON.stringify("production")
    })
  ],
  context: "window",
  external: ["react", "react-dom", "@decky/ui", "@decky/api"],
  output: {
    file: "dist/index.js",
    format: "iife",
    globals: {
      react: "SP_REACT",
      "react-dom": "SP_REACTDOM",
      "@decky/ui": "DFL",
      "@decky/api": "DECKY_API"
    },
    exports: "default"
  }
};
