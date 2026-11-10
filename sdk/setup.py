from setuptools import setup, find_packages

setup(
    name="openmodal",
    version="0.1.0",
    description="Open-source serverless Python compute platform for any GPU or CPU node",
    author="OpenModal Contributors",
    packages=find_packages(),
    install_requires=[
        "cloudpickle>=3.0.0",
        "requests>=2.28.0",
        "websockets>=12.0",
        "pydantic>=2.0.0",
    ],
    entry_points={
        "console_scripts": [
            "openmodal=openmodal.cli:main",
        ],
    },
    python_requires=">=3.9",
)

