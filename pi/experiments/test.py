import platform
import subprocess

print("Python:", platform.python_version())
print("Architecture:", platform.machine())
print("hi")

subprocess.run(["uname", "-a"])