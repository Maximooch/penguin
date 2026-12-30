import type {SidebarsConfig} from '@docusaurus/plugin-content-docs';

/**
 * Creating a sidebar enables you to:
 - create an ordered group of docs
 - render a sidebar for each doc of that group
 - provide next/previous navigation

 The sidebars can be generated from the filesystem, or explicitly defined here.

 Create as many sidebars as you want.
 */
const sidebars: SidebarsConfig = {
  // By default, Docusaurus generates a sidebar from the docs folder structure
  tutorialSidebar: [
    {
      type: 'doc',
      id: 'intro',
      label: 'Overview',
    },
    {
      type: 'doc',
      id: 'getting_started',
      label: 'Getting Started',
    },
    {
      type: 'doc',
      id: 'configuration',
      label: 'Configuration',
    },
    {
      type: 'doc',
      id: 'recommended-models',
      label: 'Recommended Models',
    },
    {
      type: 'category',
      label: 'Concepts & Architecture',
      items: [
        'system/core-runtime',
        'system/runtime-events',
        'system/context-window',
        'system/conversation-manager',
        'system/memory-system',
        'system/run-mode',
        'system/state-management',
        'system/blueprints',
        'system/orchestration',
        'system/dynamic-workflows',
      ],
    },
    {
      type: 'category',
      label: 'Guides',
      items: [
        'usage/basic_usage',
        'usage/automode',
        'usage/task_management',
        'usage/checkpointing',
        'usage/cli_commands',
        'usage/prompt_controls',
        'usage/skills',
        'usage/project_management',
        'usage/api_usage',
        'usage/python_api_reference'
      ],
    },
    {
      type: 'category',
      label: 'Operations & Advanced',
      items: [
        'advanced/custom_tools',
        'advanced/security',
        'advanced/error_handling',
        'advanced/diagnostics',
        'advanced/stop_conditions',
        'advanced/pydoll_browser_tools',
        'advanced/future_considerations',
        'advanced/roadmap',
      ],
    },
    {
      type: 'category',
      label: 'API Reference',
      items: [
        'api_reference/core',
        'api_reference/engine',
        'api_reference/chat_manager',
        'api_reference/tool_manager',
        'api_reference/parser',
        'api_reference/api_client',
        'api_reference/model_config',
        'api_reference/provider_adapters',
        'api_reference/api_server',
        'api_reference/http_routes',
        'api_reference/webui',
        'api_reference/example_requests',
      ],
    },
  ],
};

export default sidebars;
