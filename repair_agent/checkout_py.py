import os
import argparse
import sys

from d4j_checkout import checkout


def checkout_project(project_name, version):
    write_to = os.path.join("auto_gpt_workspace", "{}_{}_buggy".format(project_name.lower(), version))
    error = checkout(project_name, version, write_to)
    if error:
        print(f"Checkout failed: {error}")
        sys.exit(1)
    print(f"Checkout completed successfully: {write_to}")


parser = argparse.ArgumentParser()
parser.add_argument("project")
parser.add_argument("index")
args = parser.parse_args()

checkout_project(args.project, args.index)
